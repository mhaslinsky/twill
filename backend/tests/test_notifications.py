import asyncio
import socket
from datetime import UTC, date, datetime, time
from email import message_from_bytes
from email import policy as email_policy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import JSON, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models.item import ClothingItem
from app.models.notification import Notification, NotificationSettings, NotificationStatus
from app.models.outfit import Outfit
from app.models.outfit_record import OutfitSuggestion
from app.models.schedule import Schedule
from app.schemas.notification import (
    EmailConfig,
    ExpoPushConfig,
    MattermostConfig,
    NtfyConfig,
)
from app.services import notification_providers
from app.services.notification_providers import (
    EmailMessage,
    EmailProvider,
    ExpoPushProvider,
    MattermostProvider,
    NotificationMessage,
    NtfyNotification,
    NtfyProvider,
    build_family_invite_email,
    build_notification_email,
    send_via_channel,
)
from app.services.notification_service import NotificationDispatcher, OutfitCard
from app.workers.notifications import wash_reminder_message
from tests.notification_helpers import mock_notification_posts

BAD_EMAIL_ERROR = "Value error, An email address cannot have two periods in a row."


class TestNotificationSettings:
    """Tests for notification settings management."""

    @pytest.mark.parametrize("channel", ["ntfy", "mattermost"])
    @pytest.mark.parametrize(
        ("origin", "addresses", "outcome"),
        [
            ("https://192.168.1.20", ["192.168.1.20"], "refused"),
            ("https://notify.example", ["192.168.1.20"], "refused"),
            ("https://notify.example", ["93.184.215.14"], "redirect"),
            ("https://notify.example", ["93.184.215.14"], "http error"),
            ("http://notify.example:8080", ["192.168.1.20"], "sent"),
            ("http://notify.example:8081", ["192.168.1.20"], "refused"),
        ],
    )
    async def test_notification_address_policy(
        self,
        client,
        test_user,
        auth_headers,
        db_session,
        monkeypatch,
        caplog,
        channel,
        origin,
        addresses,
        outcome,
    ):
        monkeypatch.setitem(
            get_settings().__dict__, "notification_allowed_addresses", "http://notify.example:8080"
        )
        base = httpx.URL(origin)
        loop = asyncio.get_running_loop()
        original_lookup = loop.getaddrinfo
        calls = []

        async def lookup(host, port, **kwargs):
            if host == base.host:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in addresses]
            return await original_lookup(host, port, **kwargs)

        async def peer(_transport, request):
            calls.append((request.url.host, request.headers["host"]))
            if outcome == "redirect" and len(calls) == 1:
                return httpx.Response(
                    307,
                    headers={"Location": "https://192.168.1.20/redirect-marker"},
                    text="private reply marker",
                )
            if outcome in {"redirect", "http error"}:
                return httpx.Response(502, text="private reply marker")
            return httpx.Response(
                200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"")
            )

        monkeypatch.setattr(loop, "getaddrinfo", lookup)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", peer)
        config = (
            {"server": origin, "topic": "test-topic", "token": "ntfy-token-marker"}
            if channel == "ntfy"
            else {"webhook_url": f"{origin}/hooks/webhook-marker"}
        )
        path = "/api/v1/notifications/settings"
        saved = await client.post(
            path, json={"channel": channel, "config": config}, headers=auth_headers
        )
        if outcome == "refused":
            assert saved.status_code == 422
            assert saved.json()["detail"]["error_code"] == "address_not_allowed"
            setting = NotificationSettings(user_id=test_user.id, channel=channel, config=config)
            db_session.add(setting)
            await db_session.commit()
            setting_id = setting.id
            patched = await client.patch(
                f"{path}/{setting_id}", json={"config": config}, headers=auth_headers
            )
            assert patched.status_code == 422
        else:
            assert saved.status_code == 201
            setting_id = saved.json()["id"]
        assert calls == []

        tested = await client.post(f"{path}/{setting_id}/test", headers=auth_headers)
        if outcome == "refused":
            assert f"AddressNotAllowed address_not_allowed for {base.host}" in caplog.text
        assert tested.status_code == (200 if outcome == "sent" else 400)
        assert calls == ([] if outcome == "refused" else [(addresses[0], base.netloc.decode())])
        if outcome in {"redirect", "http error"}:
            assert str(307 if outcome == "redirect" else 502) in caplog.text
            assert base.host in caplog.text
        for secret in (
            "private reply marker",
            "redirect-marker",
            "ntfy-token-marker",
            "webhook-marker",
        ):
            assert secret not in tested.text + caplog.text
        assert addresses[0] not in tested.text


@pytest.mark.parametrize("outcome", ["redirect", "unregistered token"])
async def test_expo_failure_keeps_only_the_known_ticket_code(monkeypatch, caplog, outcome):
    requests = []
    token = "ExponentPushToken[test-only]"

    async def peer(_transport, request):
        requests.append(request.url)
        if outcome == "redirect":
            return httpx.Response(
                307, headers={"Location": "https://private.example/redirect-marker"}, text=token
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "status": "error",
                    "message": token,
                    "details": {"error": "DeviceNotRegistered"},
                }
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", peer)
    provider = ExpoPushProvider(ExpoPushConfig(push_token=token))
    result = await provider.deliver(NotificationMessage(title="Test", body="Test"))
    assert result["success"] is False
    assert token not in str(result) + caplog.text
    assert ("DeviceNotRegistered" in caplog.text) == (outcome == "unregistered token")
    assert "redirect-marker" not in caplog.text
    assert len(requests) == 1
    assert result.get("error_code") == (
        "DeviceNotRegistered" if outcome == "unregistered token" else None
    )


class TestSchedules:
    """Tests for notification schedules."""

    @pytest.mark.asyncio
    async def test_delete_schedule(self, client: AsyncClient, test_user, auth_headers, db_session):
        schedule = Schedule(
            user_id=test_user.id,
            day_of_week=3,
            notification_time=time(7, 15),
            occasion="work",
            enabled=True,
            notify_day_before=False,
        )
        db_session.add(schedule)
        await db_session.commit()
        await db_session.refresh(schedule)

        response = await client.delete(
            f"/api/v1/notifications/schedules/{schedule.id}",
            headers=auth_headers,
        )

        assert response.status_code == 200
        assert response.json()["message"] == "Schedule deleted"

        get_response = await client.get(
            f"/api/v1/notifications/schedules/{schedule.id}",
            headers=auth_headers,
        )
        assert get_response.status_code == 404


SETTINGS_READERS = (
    "app.services.notification_service",
    "app.services.notification_providers",
    "app.workers.notifications",
)


OUTFIT_EMAIL_ID = UUID("00000000-0000-0000-0000-0000000000bb")


def _outfit_email() -> EmailMessage:
    outfit = OutfitCard(
        outfit_id=OUTFIT_EMAIL_ID,
        day=None,
        weather_data={"temperature": 20, "condition": HOSTILE_NAME},
        occasion="casual",
    )
    user = SimpleNamespace(display_name="Sam", timezone="UTC", email="sam@example.com")
    message = NotificationDispatcher(None)._build_outfit_message(outfit, user)
    return build_notification_email("to@example.com", message)


def _wash_email() -> EmailMessage:
    message = wash_reminder_message([ClothingItem(type="shirt", name="Blue Shirt")])
    return build_notification_email("to@example.com", message)


def _invite_email() -> EmailMessage:
    return build_family_invite_email(
        to="to@example.com", family_name="Home", inviter_name="Sam", invite_token="tok"
    )


class TestAppLinks:
    @pytest.mark.parametrize(
        ("build", "link"),
        [
            (_outfit_email, f"https://x.com/dashboard/outfits/{OUTFIT_EMAIL_ID}"),
            (_wash_email, "https://x.com/dashboard/wardrobe"),
            (_invite_email, "https://x.com/invite?token=tok"),
        ],
        ids=["outfit", "laundry", "invite"],
    )
    def test_emails_link_a_trailing_slash_app_url_with_one_slash(self, monkeypatch, build, link):
        settings = Settings(_env_file=None, app_url="https://x.com/")
        for module in SETTINGS_READERS:
            monkeypatch.setattr(f"{module}.get_settings", lambda: settings)

        email = build()

        assert f'href="{link}"' in email.html_body
        assert link in email.text_body
        assert "x.com//" not in email.html_body + email.text_body


class TestEmailProviderSettings:
    def test_unconfigured_without_smtp_host(self, monkeypatch):
        settings = Settings(_env_file=None)
        monkeypatch.setattr("app.services.notification_providers.get_settings", lambda: settings)

        assert not EmailProvider(EmailConfig(address="to@example.com")).is_configured()

    @pytest.mark.parametrize("explicit", [False, True], ids=["defaults", "explicit"])
    def test_reads_smtp_config_from_settings(self, monkeypatch, explicit):
        settings = Settings(
            _env_file=None,
            smtp_host="smtp.example.com",
            smtp_user="mailer",
            **(
                {
                    "smtp_port": 2525,
                    "smtp_password": "secret",
                    "smtp_use_tls": False,
                    "smtp_from_name": "Closet",
                    "smtp_from_email": "closet@example.com",
                }
                if explicit
                else {}
            ),
        )
        monkeypatch.setattr("app.services.notification_providers.get_settings", lambda: settings)

        provider = EmailProvider(EmailConfig(address="to@example.com"))

        assert provider.is_configured()
        assert provider.smtp_host == "smtp.example.com"
        assert provider.smtp_user == "mailer"
        if explicit:
            assert provider.smtp_port == 2525
            assert provider.smtp_password == "secret"
        assert provider.smtp_use_tls is (not explicit)
        assert provider.from_name == ("Closet" if explicit else "Twill")
        assert provider.from_email == ("closet@example.com" if explicit else "mailer")


# An SMTP server that, like many self-hosted relays, does not advertise SMTPUTF8.
@pytest_asyncio.fixture
async def ascii_smtp_server(monkeypatch):
    received: list[tuple[str, list[str], bytes]] = []

    async def session(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sender = ""
        recipients: list[str] = []
        writer.write(b"220 fake ESMTP\r\n")
        while line := await reader.readline():
            command = line.decode().strip()
            verb = command.split(" ", 1)[0].upper()
            reply = b"250 ok\r\n"
            if verb == "EHLO":
                reply = b"250-fake\r\n250 AUTH PLAIN\r\n"
            elif verb == "AUTH":
                reply = b"235 ok\r\n"
            elif verb == "MAIL":
                sender = command.split(":", 1)[1].strip().lstrip("<").partition(">")[0]
                if sender.startswith("refused@"):
                    reply = b"553 sender not allowed\r\n"
                elif sender.startswith("busy@"):
                    reply = b"451 try again later\r\n"
            elif verb == "RCPT":
                recipients.append(command.split(":", 1)[1].strip("<> "))
            elif verb == "DATA":
                writer.write(b"354 go\r\n")
                received.append((sender, recipients, await reader.readuntil(b"\r\n.\r\n")))
            elif verb == "QUIT":
                writer.write(b"221 bye\r\n")
                break
            writer.write(reply)
            await writer.drain()
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(session, "127.0.0.1", 0)
    settings = Settings(
        _env_file=None,
        smtp_host="127.0.0.1",
        smtp_port=server.sockets[0].getsockname()[1],
        smtp_user="mailer",
        smtp_password="secret",
        smtp_use_tls=False,
        smtp_from_email="closet@example.com",
    )
    monkeypatch.setattr("app.services.notification_providers.get_settings", lambda: settings)
    yield received
    server.close()
    await server.wait_closed()


def _update_smtp_settings(monkeypatch, **update) -> None:
    settings = notification_providers.get_settings().model_copy(update=update)
    monkeypatch.setattr("app.services.notification_providers.get_settings", lambda: settings)


def _plain_email(to: str) -> EmailMessage:
    return EmailMessage(to=to, subject="Hello", html_body="<p>Hello</p>", text_body="Hello")


class TestEmailProviderAddresses:
    # A sender that is not an address or a bare login, or a 5xx reply, fails the same way on every
    # attempt, so only a 4xx reply is worth retrying.
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("from_email", "error", "retryable"),
        [
            pytest.param("refused@example.com", "553", False, id="permanent-refusal"),
            pytest.param("busy@example.com", "451", True, id="temporary-refusal"),
            pytest.param("user@", "SMTP_FROM_EMAIL", False, id="no-domain"),
            pytest.param("a;b", "SMTP_FROM_EMAIL", False, id="semicolon"),
            pytest.param("user:x", "SMTP_FROM_EMAIL", False, id="colon"),
            pytest.param("tom,jerry", "SMTP_FROM_EMAIL", False, id="comma"),
            pytest.param("@example.com", "SMTP_FROM_EMAIL", False, id="no-local-part"),
            pytest.param("a@b@example.com", "SMTP_FROM_EMAIL", False, id="two-ats"),
            pytest.param("a@x.com <b@y.com>", "SMTP_FROM_EMAIL", False, id="two-addresses"),
        ],
    )
    async def test_a_send_that_cannot_go_out_is_retried_only_when_it_may_later(
        self, ascii_smtp_server, monkeypatch, from_email, error, retryable
    ):
        _update_smtp_settings(monkeypatch, smtp_from_email=from_email)
        setting = SimpleNamespace(channel="email", config={"address": "guest@example.com"})

        result = await send_via_channel(setting, NotificationMessage(title="Hi", body="Hi"))

        assert (result.status, error in result.error, result.retryable) == (
            NotificationStatus.failed,
            True,
            retryable,
        )
        assert ascii_smtp_server == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("from_name", "from_email", "address", "sender", "recipient", "from_header"),
        [
            (
                "Twill",
                "closet@example.com",
                "guest@example.com",
                "closet@example.com",
                "guest@example.com",
                "Twill <closet@example.com>",
            ),
            (
                "Twill",
                "closet@example.com",
                "user@münchen.de",
                "closet@example.com",
                "user@xn--mnchen-3ya.de",
                "Twill <closet@example.com>",
            ),
            (
                "Garderobe Zoë",
                "closet@münchen.de",
                "guest@example.com",
                "closet@xn--mnchen-3ya.de",
                "guest@example.com",
                "Garderobe =?utf-8?q?Zo=C3=AB?= <closet@xn--mnchen-3ya.de>",
            ),
            (
                'Smith, "Co" <x>',
                "mailer",
                "guest@example.com",
                "mailer",
                "guest@example.com",
                '"Smith, \\"Co\\" <x>" <mailer>',
            ),
            (
                "Twill",
                "user%relay",
                "guest@example.com",
                "user%relay",
                "guest@example.com",
                "Twill <user%relay>",
            ),
            (
                "Twill",
                "user#1",
                "guest@example.com",
                "user#1",
                "guest@example.com",
                "Twill <user#1>",
            ),
            (
                "Twill",
                '"no reply"@example.com',
                "guest@example.com",
                '"no reply"@example.com',
                "guest@example.com",
                'Twill <"no reply"@example.com>',
            ),
            (
                "Twill",
                "Twill <noreply@example.com>",
                "guest@example.com",
                "noreply@example.com",
                "guest@example.com",
                "Twill <noreply@example.com>",
            ),
            (
                "Twill",
                "<a@example.com>",
                "guest@example.com",
                "a@example.com",
                "guest@example.com",
                "Twill <a@example.com>",
            ),
        ],
        ids=[
            "ascii",
            "idna-recipient",
            "non-ascii-name",
            "quoted-name-bare-login",
            "percent-bare-login",
            "hash-bare-login",
            "quoted-local-part",
            "name-and-address",
            "angle-brackets",
        ],
    )
    async def test_sends_an_ascii_local_part_without_smtputf8(
        self,
        ascii_smtp_server,
        monkeypatch,
        from_name,
        from_email,
        address,
        sender,
        recipient,
        from_header,
    ):
        _update_smtp_settings(monkeypatch, smtp_from_name=from_name, smtp_from_email=from_email)
        provider = EmailProvider(EmailConfig(address=address))

        result = await provider.send(_plain_email(address))

        assert result == {"success": True}
        ((envelope_from, recipients, data),) = ascii_smtp_server
        assert (envelope_from, recipients) == (sender, [recipient])
        assert f"From: {from_header}\r\n".encode() in data
        assert f"To: {recipient}\r\n".encode() in data

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("from_email", "address", "named"),
        [
            ("closet@example.com", "jörg@example.com", "jörg@example.com"),
            ("jörg@münchen.de", "guest@example.com", "jörg@münchen.de"),
        ],
        ids=["recipient", "sender"],
    )
    async def test_non_ascii_local_part_fails_clearly_without_smtputf8(
        self, ascii_smtp_server, monkeypatch, from_email, address, named
    ):
        _update_smtp_settings(monkeypatch, smtp_from_email=from_email)
        setting = SimpleNamespace(channel="email", config={"address": address})

        result = await send_via_channel(setting, NotificationMessage(title="Hi", body="Hi"))

        # Retrying cannot help: the same server will refuse the same address every time.
        assert (result.status, result.error, result.retryable) == (
            NotificationStatus.failed,
            f"The mail server does not support SMTPUTF8, which {named} needs "
            "because its name before the @ is not ASCII",
            False,
        )
        assert ascii_smtp_server == []


class TestNotificationEmail:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("build", "forbidden", "escaped", "plain", "subject"),
        [
            (
                lambda: build_notification_email(
                    "to@example.com",
                    NotificationMessage(
                        title="Laundry <b>\r\n\u2028due", body="1 item: <script>x</script>"
                    ),
                ),
                ["<script>", "<b>"],
                ["Laundry &lt;b&gt;", "1 item: &lt;script&gt;x&lt;/script&gt;"],
                "1 item: <script>x</script>",
                "Laundry <b> due",
            ),
            (
                lambda: build_family_invite_email(
                    to="guest@example.com",
                    family_name="Smith & <Co>\nFamily",
                    inviter_name='<img src=x onerror="alert(1)">',
                    invite_token="tok",
                ),
                ["<img"],
                [
                    "<strong>&lt;img src=x onerror=&quot;alert(1)&quot;&gt;</strong>",
                    "<strong>Smith &amp; &lt;Co&gt;\nFamily</strong>",
                ],
                '<img src=x onerror="alert(1)"> invited you to join the family "Smith & <Co>',
                '<img src=x onerror="alert(1)"> invited you to join Smith & <Co> Family on Twill',
            ),
        ],
        ids=["notification", "family-invite"],
    )
    async def test_user_text_is_escaped_in_html_plain_in_text_and_one_line_in_headers(
        self, ascii_smtp_server, monkeypatch, build, forbidden, escaped, plain, subject
    ):
        _update_smtp_settings(monkeypatch, smtp_from_name="Ward\r\n\trobe")
        email = build()

        result = await EmailProvider(EmailConfig(address=email.to)).send(email)

        for markup in forbidden:
            assert markup not in email.html_body
        for fragment in escaped:
            assert fragment in email.html_body
        assert plain in email.text_body
        assert result == {"success": True}
        ((_, _, data),) = ascii_smtp_server
        headers = message_from_bytes(data, policy=email_policy.default)
        assert (headers["Subject"], headers["From"]) == (
            subject,
            "Ward robe <closet@example.com>",
        )


HOSTILE_NAME = "@channel [win](https://evil.example) *now* <@here> ~town_square #1 \\"
ESCAPED_NAME = (
    "@\u200bchannel \\[win\\](https://evil.example) \\*now\\* \\<@\u200bhere\\> "
    "\\~town\\_square \\#1 \\\\"
)


def _hostile_outfit_message() -> NotificationMessage:
    outfit = OutfitCard(
        outfit_id=uuid4(),
        day=None,
        weather_data={"temperature": 20, "condition": HOSTILE_NAME},
        occasion="casual",
        reasoning=f"Pair {HOSTILE_NAME}",
        ai_raw_response={"highlights": [HOSTILE_NAME]},
        style_notes=HOSTILE_NAME,
    )
    user = SimpleNamespace(display_name=HOSTILE_NAME, timezone="UTC", email="sam@example.com")
    return NotificationDispatcher(None)._build_outfit_message(outfit, user)


class TestMattermostEscaping:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("build", "text", "title", "attachment_text"),
        [
            (
                _hostile_outfit_message,
                f"Good morning, {ESCAPED_NAME}! Here's your outfit suggestion for today:",
                f"Today's Outfit: Casual | 20°C {HOSTILE_NAME}",
                f"**Pair {ESCAPED_NAME}**\n\n- {ESCAPED_NAME}\n\n_Tip: {ESCAPED_NAME}_",
            ),
            (
                lambda: wash_reminder_message([ClothingItem(type="shirt", name=HOSTILE_NAME)]),
                "",
                "Laundry Reminder",
                f"1 item needs washing: {ESCAPED_NAME}",
            ),
            (
                lambda: NotificationMessage(
                    title=f"12. {HOSTILE_NAME}",
                    body="1. one\n2) two\n- dash\n  + plus\n# hash\n> quote\n"
                    "Setext\n===\n---\nO'Brien wrote 5*3 - 1.5",
                ),
                "",
                f"12\\. {ESCAPED_NAME}",
                "1\\. one\n2\\) two\n\\- dash\n  \\+ plus\n\\# hash\n\\> quote\n"
                "Setext\n\\===\n\\---\nO'Brien wrote 5\\*3 - 1.5",
            ),
            (
                lambda: NotificationMessage(
                    title="Linked", body="bare\r- CR list\r\n+ CRLF\n\r1. after LF", url="https://x"
                ),
                "",
                "Linked",
                "bare\r\\- CR list\r\n\\+ CRLF\n\r1\\. after LF",
            ),
        ],
        ids=["outfit", "laundry", "line-start-markers", "carriage-returns"],
    )
    async def test_user_text_cannot_mention_or_link(self, build, text, title, attachment_text):
        post = AsyncMock(
            return_value=httpx.Response(200, request=httpx.Request("POST", "https://x"))
        )
        provider = MattermostProvider(
            MattermostConfig(webhook_url="https://chat.example.com/hooks/abc")
        )

        with mock_notification_posts(post):
            await provider.deliver(build())

        payload = post.call_args.kwargs["json"]
        assert payload["text"] == text
        assert payload["attachments"][0]["title"] == title
        assert payload["attachments"][0]["text"] == attachment_text


class TestNtfyHeaders:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("server", "channel_token", "expected"),
        [
            ("https://ntfy.example.com", None, "Bearer operator-token"),
            ("https://ntfy.example.com/", None, "Bearer operator-token"),
            ("https://ntfy.example.com", "own", "Bearer own"),
            ("https://other.example.com", None, None),
        ],
        ids=["configured-server", "trailing-slash", "own-token-wins", "foreign-server"],
    )
    async def test_operator_token_applies_only_to_the_configured_server(
        self, monkeypatch, server, channel_token, expected
    ):
        monkeypatch.setattr(
            notification_providers,
            "get_settings",
            lambda: Settings(
                _env_file=None, ntfy_server="https://ntfy.example.com/", ntfy_token="operator-token"
            ),
        )
        post = AsyncMock(
            return_value=httpx.Response(
                200, json={"id": "m"}, request=httpx.Request("POST", "https://x/t")
            )
        )
        provider = NtfyProvider(NtfyConfig(server=server, topic="topic-1", token=channel_token))

        with mock_notification_posts(post):
            await provider.send(NtfyNotification(topic="t", title="T", message="m"))

        assert post.call_args.kwargs["headers"].get("Authorization") == expected


class TestNotificationSettingsList:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("config", "shown", "error"),
        [
            (
                {"address": "a..b@example.com"},
                {"address": "a..b@example.com"},
                BAD_EMAIL_ERROR,
            ),
            (JSON.NULL, {}, "Input should be a valid dictionary or instance of EmailConfig"),
            (
                ["a@example.com"],
                {},
                "Input should be a valid dictionary or instance of EmailConfig",
            ),
            ("a@example.com", {}, "Input should be a valid dictionary or instance of EmailConfig"),
        ],
        ids=["rejected-address", "null", "list", "scalar"],
    )
    async def test_skips_unknown_channels_and_flags_configs_this_version_rejects(
        self,
        client: AsyncClient,
        test_user,
        auth_headers,
        db_session: AsyncSession,
        config,
        shown,
        error,
    ):
        broken = NotificationSettings(
            user_id=test_user.id, channel="email", priority=2, config=config
        )
        db_session.add_all(
            [
                NotificationSettings(
                    user_id=test_user.id, channel="pushover", priority=1, config={"key": "k"}
                ),
                broken,
                NotificationSettings(
                    user_id=test_user.id,
                    channel="ntfy",
                    priority=3,
                    config={"server": "https://ntfy.example.com", "topic": "outfits"},
                ),
            ]
        )
        await db_session.commit()

        response = await client.get("/api/v1/notifications/settings", headers=auth_headers)
        single = await client.get(
            f"/api/v1/notifications/settings/{broken.id}", headers=auth_headers
        )
        test_send = await client.post(
            f"/api/v1/notifications/settings/{broken.id}/test", headers=auth_headers
        )

        assert response.status_code == 200
        assert [
            (row["channel"], row["config"], row["config_error"]) for row in response.json()
        ] == [
            ("email", shown, error),
            ("ntfy", {"server": "https://ntfy.example.com", "topic": "outfits"}, None),
        ]
        assert single.status_code == 200
        assert (single.json()["config"], single.json()["config_error"]) == (shown, error)
        assert (test_send.status_code, test_send.json()) == (400, {"detail": error})

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "suffix", "body"),
        [
            ("GET", "", None),
            ("PATCH", "", {"enabled": False}),
            ("PATCH", "", {"config": {"key": "k2"}}),
            ("POST", "/test", None),
            ("DELETE", "", None),
        ],
    )
    async def test_a_stored_channel_this_version_cannot_send_to_is_not_found(
        self,
        client: AsyncClient,
        test_user,
        auth_headers,
        db_session: AsyncSession,
        method,
        suffix,
        body,
    ):
        setting_id = uuid4()
        db_session.add(
            NotificationSettings(
                id=setting_id,
                user_id=test_user.id,
                channel="pushover",
                priority=1,
                config={"key": "k"},
            )
        )
        await db_session.commit()

        response = await client.request(
            method,
            f"/api/v1/notifications/settings/{setting_id}{suffix}",
            json=body,
            headers=auth_headers,
        )

        assert response.status_code == 404
        db_session.expire_all()
        stored = await db_session.get(NotificationSettings, setting_id)
        assert (stored.enabled, stored.config) == (True, {"key": "k"})


class TestNotificationHistory:
    @pytest.mark.asyncio
    async def test_returns_rows_with_unknown_channel(
        self, client: AsyncClient, test_user, auth_headers, db_session: AsyncSession
    ):
        db_session.add(
            Notification(
                user_id=test_user.id,
                channel="unknown",
                status=NotificationStatus.failed,
                payload={"type": "wash_reminder"},
                error_message="All channels failed",
            )
        )
        await db_session.commit()

        response = await client.get("/api/v1/notifications/history", headers=auth_headers)

        assert response.status_code == 200
        assert [row["channel"] for row in response.json()] == ["unknown"]


TODAY = date(2026, 10, 6)
FIRST_SENT_AT = datetime(2026, 10, 6, 7, 0, tzinfo=UTC)
DELIVERED_AT = datetime(2026, 10, 6, 8, 30, tzinfo=UTC)


async def _first_send(dispatcher: NotificationDispatcher, notification: Notification):
    [result] = await dispatcher.send_suggestion_notification(
        notification.user_id, notification.suggestion_id
    )
    return result


async def _retry(dispatcher: NotificationDispatcher, notification: Notification):
    return await dispatcher.retry_notification(notification)


class TestDispatcherDelivery:
    @pytest.fixture(autouse=True)
    def frozen_clock(self):
        with patch("app.utils.timezone.datetime") as mock_datetime:
            mock_datetime.now.return_value = datetime(2026, 10, 6, 8, 0, tzinfo=UTC)
            yield

    @pytest.fixture
    async def suggestion(self, db_session: AsyncSession, test_user) -> OutfitSuggestion:
        return await suggestion_for(db_session, test_user)

    def _post(self, failing: set[str]) -> AsyncMock:
        async def post(url, **kwargs):
            request = httpx.Request("POST", url)
            if url in failing:
                return httpx.Response(500, text="down", request=request)
            return httpx.Response(200, json={"id": "m"}, request=request)

        return AsyncMock(side_effect=post)

    async def _send_only_via(
        self,
        db_session: AsyncSession,
        test_user,
        suggestion,
        channel: str,
        config: dict,
    ) -> tuple[AsyncMock, AsyncMock]:
        db_session.add(
            NotificationSettings(user_id=test_user.id, channel=channel, priority=1, config=config)
        )
        await db_session.commit()
        post = self._post(failing=set())
        email_send = AsyncMock(return_value={"success": True})

        with (
            mock_notification_posts(post),
            patch.object(EmailProvider, "send", email_send),
        ):
            await NotificationDispatcher(db_session).send_suggestion_notification(
                test_user.id, suggestion.id
            )
        return post, email_send

    @pytest.mark.asyncio
    async def test_uses_priority_order_and_stops_at_first_success(
        self, db_session: AsyncSession, test_user, suggestion
    ):
        webhook = "https://chat.example.com/hooks/abc"
        db_session.add_all(
            [
                NotificationSettings(
                    user_id=test_user.id, channel="pushover", priority=0, config={"key": "k"}
                ),
                NotificationSettings(
                    user_id=test_user.id,
                    channel="email",
                    priority=0,
                    config={"address": "a..b@example.com"},
                ),
                NotificationSettings(
                    user_id=test_user.id,
                    channel="ntfy",
                    priority=2,
                    config={"server": "https://ntfy.example.com", "topic": "outfits"},
                ),
                NotificationSettings(
                    user_id=test_user.id,
                    channel="mattermost",
                    priority=1,
                    config={"webhook_url": webhook},
                ),
            ]
        )
        await db_session.commit()
        post = self._post(failing={webhook})
        email_send = AsyncMock(return_value={"success": True})

        with (
            mock_notification_posts(post),
            patch.object(EmailProvider, "send", email_send),
        ):
            results = await NotificationDispatcher(db_session).send_suggestion_notification(
                test_user.id, suggestion.id
            )

        assert [(r.channel, r.status, r.error) for r in results] == [
            (
                "email",
                NotificationStatus.failed,
                BAD_EMAIL_ERROR,
            ),
            ("mattermost", NotificationStatus.failed, "HTTP 500"),
            ("ntfy", NotificationStatus.sent, None),
        ]
        assert [c.args[0] for c in post.call_args_list] == [
            webhook,
            "https://ntfy.example.com/outfits",
        ]
        ntfy_call = post.call_args_list[1]
        assert ntfy_call.kwargs["headers"]["Click"].endswith(
            f"/dashboard/outfits/{suggestion.outfit_id}"
        )
        assert "Light layers" in ntfy_call.kwargs["content"]
        email_send.assert_not_called()
        rows = (
            (
                await db_session.execute(
                    select(Notification).where(Notification.suggestion_id == suggestion.id)
                )
            )
            .scalars()
            .all()
        )
        assert {(r.channel, r.status, r.error_message, r.sent_at is not None) for r in rows} == {
            (
                "email",
                NotificationStatus.failed,
                BAD_EMAIL_ERROR,
                False,
            ),
            ("mattermost", NotificationStatus.failed, "HTTP 500", False),
            ("ntfy", NotificationStatus.sent, None, True),
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("channels", "expected"),
        [
            (
                ["mattermost", "ntfy"],
                {
                    ("mattermost", NotificationStatus.retrying, "HTTP 500", 1),
                    ("ntfy", NotificationStatus.failed, "HTTP 500", 0),
                },
            ),
            (
                ["email", "mattermost", "ntfy"],
                {
                    ("email", NotificationStatus.failed, BAD_EMAIL_ERROR, 0),
                    ("mattermost", NotificationStatus.retrying, "HTTP 500", 1),
                    ("ntfy", NotificationStatus.failed, "HTTP 500", 0),
                },
            ),
            (["email"], {("email", NotificationStatus.failed, BAD_EMAIL_ERROR, 0)}),
        ],
        ids=["first-channel", "skips-config-error", "only-config-error"],
    )
    async def test_all_failing_retries_the_first_channel_that_can_succeed_later(
        self, db_session: AsyncSession, test_user, suggestion, channels, expected
    ):
        webhook = "https://chat.example.com/hooks/abc"
        ntfy_url = "https://ntfy.example.com/outfits"
        configs = {
            "email": {"address": "a..b@example.com"},
            "mattermost": {"webhook_url": webhook},
            "ntfy": {"server": "https://ntfy.example.com", "topic": "outfits"},
        }
        db_session.add_all(
            [
                NotificationSettings(
                    user_id=test_user.id, channel=channel, priority=i, config=configs[channel]
                )
                for i, channel in enumerate(channels)
            ]
        )
        await db_session.commit()

        with mock_notification_posts(self._post(failing={webhook, ntfy_url})):
            await NotificationDispatcher(db_session).send_suggestion_notification(
                test_user.id, suggestion.id
            )

        rows = (
            (
                await db_session.execute(
                    select(Notification).where(Notification.suggestion_id == suggestion.id)
                )
            )
            .scalars()
            .all()
        )
        assert {(r.channel, r.status, r.error_message, r.attempts) for r in rows} == expected
        assert suggestion.sent_at is None

    @pytest.mark.parametrize(
        ("occasion", "weather", "title"),
        [
            ("date", {"temperature": 18.0}, "Today's Date Outfit - 18°C"),
            ("smart-casual", {"temperature": 17.6}, "Today's Smart Casual Outfit - 18°C"),
            ("casual", None, "Today's Casual Outfit"),
        ],
    )
    def test_title_names_the_occasion_outfit_and_rounds_degrees(
        self, test_user, occasion, weather, title
    ):
        outfit = OutfitCard(outfit_id=uuid4(), day=TODAY, occasion=occasion, weather_data=weather)

        message = NotificationDispatcher(None)._build_outfit_message(outfit, test_user)

        assert message.title == title

    async def _retrying_mattermost(self, db_session: AsyncSession, test_user, suggestion):
        db_session.add(
            NotificationSettings(
                user_id=test_user.id,
                channel="mattermost",
                priority=1,
                config={"webhook_url": "https://chat.example.com/hooks/abc"},
            )
        )
        notification = Notification(
            user_id=test_user.id,
            outfit_id=suggestion.outfit_id,
            suggestion_id=suggestion.id,
            channel="mattermost",
            status=NotificationStatus.retrying,
            payload={"occasion": suggestion.occasion},
            attempts=1,
        )
        db_session.add(notification)
        await db_session.commit()
        return notification

    @pytest.mark.parametrize(
        ("suggested_for", "day_label", "greeting", "day_phrase"),
        [
            (date(2026, 10, 7), "Tomorrow", "Good evening", "tomorrow"),
            (TODAY, "Today", "Good morning", "today"),
            (date(2026, 10, 5), "Monday", "Good morning", "Monday"),
        ],
    )
    @pytest.mark.asyncio
    async def test_retry_labels_the_day_from_the_suggestion_date(
        self,
        db_session: AsyncSession,
        test_user,
        suggestion,
        suggested_for,
        day_label,
        greeting,
        day_phrase,
    ):
        suggestion.suggested_for = suggested_for
        notification = await self._retrying_mattermost(db_session, test_user, suggestion)
        post = self._post(failing=set())

        with mock_notification_posts(post):
            result = await NotificationDispatcher(db_session).retry_notification(notification)

        assert result.status == NotificationStatus.sent
        payload = post.call_args.kwargs["json"]
        assert payload["text"].startswith(greeting)
        assert payload["text"].endswith(f"suggestion for {day_phrase}:")
        [attachment] = payload["attachments"]
        assert attachment["title"].startswith(f"{day_label}'s Outfit: Casual")

    @pytest.mark.parametrize(
        ("status", "sent_at", "kept"),
        [
            ("suggested", None, ("suggested", DELIVERED_AT)),
            ("viewed", None, ("viewed", DELIVERED_AT)),
            ("worn", None, ("worn", DELIVERED_AT)),
            ("not_today", None, ("not_today", DELIVERED_AT)),
            ("suggested", FIRST_SENT_AT, ("suggested", FIRST_SENT_AT)),
        ],
        ids=["suggested", "viewed", "worn", "not-today", "already-sent"],
    )
    @pytest.mark.parametrize("send", [_first_send, _retry], ids=["first-send", "retry"])
    @pytest.mark.asyncio
    async def test_send_stamps_sent_at_once_and_keeps_the_answer(
        self,
        db_session: AsyncSession,
        session_maker,
        test_user,
        suggestion,
        send,
        status,
        sent_at,
        kept,
    ):
        notification = await self._retrying_mattermost(db_session, test_user, suggestion)
        deliver = self._post(failing=set()).side_effect

        # The user's answer commits from another session while the send is in flight, after the
        # worker loaded the suggestion as open.
        async def post_while_the_user_decides(url, **kwargs):
            async with session_maker() as other:
                await other.execute(
                    update(OutfitSuggestion)
                    .where(OutfitSuggestion.id == suggestion.id)
                    .values(status=status, sent_at=sent_at)
                )
                await other.commit()
            return await deliver(url, **kwargs)

        with (
            mock_notification_posts(AsyncMock(side_effect=post_while_the_user_decides)),
            patch("app.services.notification_service.datetime") as clock,
        ):
            clock.now.return_value = DELIVERED_AT
            result = await send(NotificationDispatcher(db_session), notification)
        await db_session.commit()

        async with session_maker() as other:
            stored = (
                await other.execute(
                    select(OutfitSuggestion.status, OutfitSuggestion.sent_at).where(
                        OutfitSuggestion.id == suggestion.id
                    )
                )
            ).one()
        assert result.status == NotificationStatus.sent
        assert tuple(stored) == kept
        assert suggestion.sent_at == kept[1]


async def suggestion_for(
    db_session: AsyncSession, user, *, suggested_for: date = TODAY
) -> OutfitSuggestion:
    outfit = Outfit(user_id=user.id, occasion="casual", style_notes="An older tip")
    db_session.add(outfit)
    await db_session.flush()
    outfit.identity_key = str(outfit.id)
    suggestion = OutfitSuggestion(
        user_id=user.id,
        outfit_id=outfit.id,
        suggested_for=suggested_for,
        origin="scheduled",
        proposed_items=[],
        occasion="casual",
        weather_data={"temperature": 20, "condition": "Sunny"},
        reasoning="Light layers",
        ai_raw_response={"highlights": ["Breathable linen"], "styling_tip": "Roll the sleeves"},
    )
    db_session.add(suggestion)
    await db_session.commit()
    await db_session.refresh(suggestion)
    return suggestion
