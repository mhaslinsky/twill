import asyncio
import json
from datetime import datetime
from io import BytesIO
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.fernet import Fernet
from PIL import Image
from sqlalchemy import select

from app.models.ai_call import AICall
from app.models.chat import ConnectionKind, EventKind, TurnStatus
from app.models.chat_connection import ChatConnection
from app.services import ai_telemetry_service, own_key_connection
from app.services.chat_photos import prepare_photo
from app.services.chat_runner import ChatRunner
from app.services.chat_secrets import chat_cipher, key_scope, seal_key
from app.services.chat_store import ChatStore
from app.services.image_service import ImageService, _flatten_to_rgb
from app.services.own_key_connection import OwnKeyConnection
from app.services.pinned_ai import PinnedClient
from tests.test_chat_runner import HANG_TIMEOUT
from tests.test_outfit_read_api import wardrobe

ADDRESS = "https://own-key.example/v1"
TEST_KEY = "test-own-key"
SECRET_REPLY = "private-reply"
USAGE = {"prompt_tokens": 53, "completion_tokens": 11, "total_tokens": 64, "cost": 0.002}


def result(message, **extra):
    return {"choices": [{"message": message}], **extra}


def lookup(call_id, name="my_rules", arguments="{}"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


@pytest.fixture
def own_chat(db_session, session_maker, test_user, monkeypatch):
    async def run(respond, *, history=(), photos=(), sequence=None):
        cipher = chat_cipher(Fernet.generate_key().decode())
        db_session.add(
            ChatConnection(
                user_id=test_user.id,
                kind="own_key",
                address=ADDRESS,
                model="test-model",
                revision=uuid4(),
                encrypted_key=seal_key(
                    cipher, key_scope(test_user.id, "own_key", ADDRESS), TEST_KEY
                ),
            )
        )
        test_user.timezone = "Pacific/Kiritimati"
        await db_session.commit()
        monkeypatch.setattr(ai_telemetry_service, "_enqueue", ORIGINAL_ENQUEUE)
        monkeypatch.setattr(ai_telemetry_service, "async_session_maker", session_maker)

        requests = []
        sizes = []

        def handle(request):
            assert str(request.url) == "https://8.8.8.8/v1/chat/completions"
            assert request.headers["Host"] == "own-key.example"
            assert request.headers["Authorization"] == f"Bearer {TEST_KEY}"
            sizes.append(len(request.content))
            body = json.loads(request.content)
            requests.append(body)
            response = respond(body, len(requests))
            return httpx.Response(response.status_code, stream=httpx.ByteStream(response.content))

        async def connect(cls, url, *, private, timeout):
            assert str(url) == ADDRESS and private is False
            client = cls(url, ["8.8.8.8"], timeout=timeout, verify=True)
            await client._client.aclose()
            client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
            return client

        monkeypatch.setattr(PinnedClient, "connect", classmethod(connect))
        store = ChatStore(session_maker)
        runner = ChatRunner(
            store, {ConnectionKind.OWN_KEY: OwnKeyConnection(session_maker, cipher)}
        )
        await runner.start()
        try:
            chat = await store.create(test_user.id, ConnectionKind.OWN_KEY)
            messages = sequence or [(message, ()) for message in history] + [
                ("What should I wear tomorrow?", photos)
            ]
            for message, uploads in messages:
                turn = await runner.send(
                    test_user.id,
                    chat,
                    uuid4(),
                    message,
                    photos=tuple(prepare_photo(photo, "photo.jpg") for photo in uploads),
                )
                async with asyncio.timeout(HANG_TIMEOUT):
                    await runner.wait_idle()
            await ai_telemetry_service.drain_recordings()
            latest, events = await store.poll(test_user.id, chat)
            records = (
                await db_session.scalars(
                    select(AICall)
                    .where(AICall.resource_id == turn.turn_id)
                    .order_by(AICall.created_at)
                )
            ).all()
            return latest.status, events, records, requests, sizes
        finally:
            await runner.close()

    return run


ORIGINAL_ENQUEUE = ai_telemetry_service._enqueue


async def test_photo_reaches_own_key_without_location(own_chat, monkeypatch):
    import base64

    source = BytesIO()
    photo = Image.new("RGB", (20, 10), "blue")
    exif = Image.Exif()
    exif[34853] = {1: "N", 2: (40.0, 30.0, 0.0), 3: "E", 4: (10.0, 20.0, 0.0)}
    photo.save(source, "JPEG", exif=exif, comment=b"made-up private comment")
    with Image.open(BytesIO(source.getvalue())) as original:
        assert 34853 in original.getexif()
        assert original.info["comment"] == b"made-up private comment"

    def respond(body, number):
        content = body["messages"][-1]["content"]
        encoded = content[0]["image_url"]["url"].split(",", 1)[1]
        with Image.open(BytesIO(base64.b64decode(encoded))) as sent:
            assert not sent.getexif()
            assert "comment" not in sent.info
        assert content[1]["type"] == "text"
        return httpx.Response(200, json=result({"content": "Looks good"}))

    status, _events, records, requests, _sizes = await own_chat(respond, photos=[source.getvalue()])
    assert status == TurnStatus.FINISHED
    assert len(requests) == 1
    for record in records:
        assert source.getvalue().hex() not in repr(record.__dict__)
        assert "data:image/jpeg;base64," not in repr(record.__dict__)

    palette = Image.new("P", (1, 1))
    palette.putpalette([0, 0, 0] * 256)
    palette.info["transparency"] = 0
    opaque_palette = Image.new("P", (1, 1))
    opaque_palette.putpalette([12, 34, 56] * 256)
    grayscale = Image.new("LA", (2, 1))
    grayscale.putdata([(0, 0), (0, 128)])
    assert list(_flatten_to_rgb(grayscale).getdata()) == [(255, 255, 255), (127, 127, 127)]
    cases = [
        (Image.new("RGBA", (1, 1), (0, 0, 0, 0)), (255, 255, 255)),
        (Image.new("RGBA", (1, 1), (0, 0, 0, 128)), (127, 127, 127)),
        (palette, (255, 255, 255)),
        (opaque_palette, (12, 34, 56)),
        (Image.new("RGB", (1, 1), (12, 34, 56)), (12, 34, 56)),
        (Image.new("L", (1, 1), 42), (42, 42, 42)),
        (Image.new("1", (1, 1), 1), (255, 255, 255)),
        (Image.new("CMYK", (1, 1), (0, 0, 0, 0)), (255, 255, 255)),
    ]
    for image, expected in cases:
        assert _flatten_to_rgb(image).getpixel((0, 0)) == expected

    def damaged_photo(data, extension):
        raise SyntaxError("damaged image")

    monkeypatch.setattr(ImageService, "_open_bounded", damaged_photo)
    with pytest.raises(ValueError, match="Invalid photo"):
        prepare_photo(b"damaged", "photo.jpg")


@pytest.mark.parametrize(
    ("status_code", "message", "switch_tokens"),
    [
        (404, "No endpoints found that support image input", False),
        (400, "unknown variant `image_url`, expected `text`", True),
    ],
)
async def test_photo_followup_and_model_refusal(own_chat, status_code, message, switch_tokens):
    source = BytesIO()
    Image.new("RGB", (20, 10), "blue").save(source, "JPEG")
    sequence = [
        (" " if switch_tokens else "", [source.getvalue()]),
        ("And blue trousers?", []),
        ("New photo", [source.getvalue()]),
        ("Text only", []),
    ]

    def respond(body, number):
        if number == 1:
            assert [part["type"] for part in body["messages"][-1]["content"]] == ["image_url"]
        if number == 2 and switch_tokens:
            return httpx.Response(400, json={"error": {"param": "max_tokens"}})
        rejected = 3 if switch_tokens else 2
        if number == rejected:
            assert any(isinstance(entry["content"], list) for entry in body["messages"])
            return httpx.Response(status_code, json={"error": {"message": message}})
        if number == rejected + 1:
            assert all(not isinstance(entry["content"], list) for entry in body["messages"])
            assert any(entry.get("content") == "[photo]" for entry in body["messages"])
            if switch_tokens:
                assert "max_completion_tokens" in body
        if number == rejected + 2:
            return httpx.Response(status_code, json={"error": {"message": message}})
        if number == rejected + 3:
            assert all(not isinstance(entry["content"], list) for entry in body["messages"])
        return httpx.Response(200, json=result({"content": "Looks good"}))

    status, events, _records, requests, _sizes = await own_chat(respond, sequence=sequence)
    assert [part["type"] for part in requests[0]["messages"][-1]["content"]] == ["image_url"]
    if switch_tokens:
        assert "max_completion_tokens" in requests[2]
        assert any(isinstance(entry["content"], list) for entry in requests[2]["messages"])
    retried = requests[3 if switch_tokens else 2]["messages"]
    assert all(not isinstance(entry["content"], list) for entry in retried)
    assert any(entry.get("content") == "[photo]" for entry in retried)
    assert status == TurnStatus.FINISHED and len(requests) == (6 if switch_tokens else 5)
    errors = [event.payload["code"] for event in events if event.kind == EventKind.ERROR]
    assert errors == ["photos_unsupported"]


@pytest.mark.parametrize(
    "message", ["Image cannot exceed 512 KB", "llama3.2-vision does not support tools"]
)
async def test_photo_errors_unrelated_to_image_support(own_chat, message):
    source = BytesIO()
    Image.new("RGB", (20, 10), "blue").save(source, "JPEG")
    status, events, _records, _requests, _sizes = await own_chat(
        lambda body, number: httpx.Response(400, json={"error": {"message": message}}),
        photos=[source.getvalue()],
    )
    assert status == TurnStatus.FAILED
    assert [event.payload["code"] for event in events if event.kind == EventKind.ERROR] == [
        "bad_reply"
    ]


def assert_closed(body):
    open_ids = []
    for message in body["messages"]:
        if message["role"] == "assistant" and message.get("tool_calls"):
            assert not open_ids
            open_ids = [call["id"] for call in message["tool_calls"]]
        elif message["role"] == "tool":
            assert message["tool_call_id"] == open_ids.pop(0)
        else:
            assert not open_ids
    assert not open_ids


async def test_own_key_lookups_token_fallback_and_private_record(own_chat):
    reasoning = "private reasoning from the provider"
    signature = "opaque provider signature"
    assistant_message = {
        "role": "assistant",
        "content": None,
        "reasoning_content": reasoning,
        "tool_calls": [
            lookup("rules") | {"thought_signature": signature},
            lookup("closet", "search_closet"),
            lookup("broken", arguments="[1]"),
            lookup("missing", "unlisted"),
            *(lookup(f"over-{index}") for index in range(14)),
        ],
    }

    def respond(body, number):
        if number == 1:
            assert body["max_tokens"] == 4000
            return httpx.Response(
                400, json={"error": {"param": "max_tokens", "message": SECRET_REPLY}}
            )
        assert body["max_completion_tokens"] == 4000
        assert "max_tokens" not in body and body["stream"] is False
        if number == 2:
            return httpx.Response(200, json=result(assistant_message))
        assert body["tool_choice"] == "none" and body["tools"]
        assert_closed(body)
        echoed = next(message for message in body["messages"] if message["role"] == "assistant")
        if (
            echoed.get("reasoning_content") != reasoning
            or echoed["tool_calls"][0].get("thought_signature") != signature
        ):
            return httpx.Response(400, json={"error": {"message": "Missing assistant metadata"}})
        results = {
            item["tool_call_id"]: json.loads(item["content"])
            for item in body["messages"]
            if item["role"] == "tool"
        }
        assert "data" in results["rules"] and "data" in results["closet"]
        assert results["broken"] == {"error": "invalid_arguments"}
        assert results["missing"] == {"error": "unknown_tool"}
        assert results["over-13"] == {"error": "limit_exceeded"}
        return httpx.Response(
            200, json=result({"content": json.dumps({"answer": SECRET_REPLY})}, usage=USAGE)
        )

    status, events, records, requests, _ = await own_chat(respond)
    assert status == TurnStatus.FINISHED
    assert len(requests) == 3
    today = datetime.now(ZoneInfo("Pacific/Kiritimati")).date()
    assert (
        requests[0]["messages"][0]["content"].splitlines()[-1] == f"Today is {today:%A}, {today}."
    )
    assert sum(event.kind == EventKind.TOOL_RESULT for event in events) == 16
    broken = next(event for event in events if event.payload.get("call_id") == "broken")
    assert broken.payload["arguments"] == {}
    assert any(SECRET_REPLY in event.payload.get("text", "") for event in events)
    assert all(
        value not in str([event.payload for event in events]) for value in (reasoning, signature)
    )
    assert [record.http_status for record in records] == [400, 200, 200]
    for record in records:
        fields = {column.name: getattr(record, column.name) for column in AICall.__table__.columns}
        assert record.provider == "own_key" and record.requested_model == "test-model"
        assert record.answer is None and record.request_bytes > 0 and record.latency_ms >= 0
        assert all(
            value not in str(fields)
            for value in (SECRET_REPLY, TEST_KEY, ADDRESS, "own-key.example", reasoning, signature)
        )
    assert records[-1].usage == {key: value for key, value in USAGE.items() if key != "cost"}
    assert float(records[-1].reported_cost) == USAGE["cost"]


@pytest.mark.parametrize(
    ("status_code", "payload", "code"),
    [
        (401, {"error": {"message": SECRET_REPLY}}, "key_refused"),
        (429, {"error": {"message": SECRET_REPLY}}, "quota_reached"),
        (404, {"error": {"message": SECRET_REPLY}}, "model_unavailable"),
        (500, {"error": {"message": SECRET_REPLY}}, "service_down"),
        (200, {"choices": []}, "bad_reply"),
        (200, result({"content": "X" * 135_000}), "bad_reply"),
        (
            200,
            {"choices": [{"message": {"content": "A partial answer"}, "finish_reason": "length"}]},
            "limit_exceeded",
        ),
    ],
)
async def test_own_key_provider_errors(own_chat, status_code, payload, code):
    status, events, records, requests, _ = await own_chat(
        lambda body, number: httpx.Response(status_code, json=payload)
    )
    assert status == TurnStatus.FAILED
    assert [event.payload for event in events if event.kind == EventKind.ERROR] == [{"code": code}]
    if code == "limit_exceeded":
        assert [event.payload for event in events if event.kind == EventKind.TEXT] == [
            {"text": "A partial answer"}
        ]
    assert len(requests) == len(records) == 1
    assert records[0].error_kind == code and records[0].answer is None


@pytest.mark.parametrize(
    ("argument_size", "unexpected_final_calls"),
    [
        pytest.param(0, False, id="call-limit"),
        pytest.param(7000, False, id="byte-limit"),
        pytest.param(0, True, id="text-with-unexpected-final-call"),
    ],
)
async def test_own_key_final_call_at_request_limits(
    own_chat, argument_size, unexpected_final_calls, monkeypatch
):
    budget = own_key_connection.TURN_BYTES
    if not argument_size:
        budget *= 2
        monkeypatch.setattr(own_key_connection, "TURN_BYTES", budget)

    def respond(body, number):
        assert_closed(body)
        if body["tool_choice"] == "none":
            assert body["tools"]
            message = {"content": "Done"}
            if unexpected_final_calls:
                message["tool_calls"] = [lookup("after-final")]
            return httpx.Response(200, json=result(message))
        args = json.dumps({"invalid": "x" * argument_size}) if argument_size else "{}"
        calls = 12 if argument_size and number == 1 else 1
        return httpx.Response(
            200,
            json=result(
                {
                    "tool_calls": [
                        lookup(f"call-{number}-{index}", arguments=args if number == 1 else "{}")
                        for index in range(calls)
                    ]
                }
            ),
        )

    status, events, records, requests, sizes = await own_chat(respond)
    assert status == TurnStatus.FINISHED
    assert [event.payload["text"] for event in events if event.kind == EventKind.TEXT] == ["Done"]
    assert all(event.payload.get("call_id") != "after-final" for event in events)
    assert len(records) == len(requests)
    if argument_size:
        assert 1 < len(requests) < own_key_connection.MAX_CALLS
    else:
        assert len(requests) == own_key_connection.MAX_CALLS
    assert sum(sizes) <= budget
    assert [request["tool_choice"] for request in requests] == ["auto"] * (len(requests) - 1) + [
        "none"
    ]


async def test_own_key_keeps_whole_newest_exchanges(own_chat):
    def respond(body, number):
        return httpx.Response(200, json=result({"content": f"answer-{number} " + "a" * 8000}))

    old = "old question " + "a" * 8000
    newest = "newer question " + "b" * 8000
    status, _, _, requests, _ = await own_chat(respond, history=(old, newest))
    assert status == TurnStatus.FINISHED
    messages = requests[-1]["messages"][1:]
    assert [message["role"] for message in messages] == ["user", "assistant", "user"]
    assert messages[0]["content"] == newest and messages[1]["content"].startswith("answer-2")


async def test_own_key_offers_card_and_remembers_it(own_chat, db_session, test_user):
    pieces = await wardrobe(db_session, test_user.id, "t-shirt", "jeans")
    ids = [str(piece.id) for piece in pieces.values()]
    day = datetime.now(ZoneInfo("Pacific/Kiritimati")).date().isoformat()

    def respond(body, number):
        if number == 1:
            arguments = json.dumps(
                {"day": day, "piece_ids": ids, "name": "A look", "reason": "Today"}
            )
            return httpx.Response(
                200, json=result({"tool_calls": [lookup("offer", "offer_outfit", arguments)]})
            )
        if number == 2:
            tool_result = next(message for message in body["messages"] if message["role"] == "tool")
            assert json.loads(tool_result["content"])["data"]["shown"] is True
        return httpx.Response(200, json=result({"content": "Done"}))

    status, events, _, requests, _ = await own_chat(respond, history=("Suggest an outfit",))
    assert status == TurnStatus.FINISHED
    card = next(event for event in events if event.kind == EventKind.CARD)
    assert card.payload["card"]["piece_ids"] == ids
    answer = next(
        message["content"] for message in requests[-1]["messages"] if message["role"] == "assistant"
    )
    assert all(value in answer for value in (day, "A look", *ids))
