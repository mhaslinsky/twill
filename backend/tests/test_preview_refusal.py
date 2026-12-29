import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app.models.preview import OutfitPreview, PreviewFeedback
from app.services import preview_service
from app.utils.prompts import load_prompt
from tests.test_image_undo_replace import _jpeg_bytes
from tests.test_outfit_preview import configure_layers, request_prompt, upload, upload_angle
from tests.test_outfit_preview import preview_setup as preview_setup

NOTE = "throwing a punch at a tourist"
REASON = "I cannot generate images depicting violence against people."
LAYERED = [("t-shirt", "base"), ("jacket", "outer"), ("pants", "base")]


def answered(*parts, **candidate):
    return {"candidates": [{"content": {"parts": list(parts)}, **candidate}]}


PICTURE = {"inlineData": {"data": base64.b64encode(_jpeg_bytes()).decode()}}
REFUSAL = answered({"text": f"REFUSED: {REASON}"}, finishReason="STOP")


@pytest.fixture
def gemini(monkeypatch):
    """The provider's HTTP answers, a picture unless a test queues something else."""
    from app.services import ai_telemetry_service

    fake = SimpleNamespace(requests=[], records=[], answers=[])
    monkeypatch.setattr(ai_telemetry_service, "_enqueue", fake.records.append)

    async def respond(_client, url, **kwargs):
        fake.requests.append(json.loads(kwargs["content"]))
        payload = fake.answers.pop(0) if fake.answers else answered(PICTURE)
        return httpx.Response(200, request=httpx.Request("POST", url), json=payload)

    real_post = httpx.AsyncClient.post

    async def post(client, url, **kwargs):
        if "generativelanguage" in str(url):
            return await respond(client, url, **kwargs)
        return await real_post(client, url, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return fake


@pytest.fixture
def studio(client, auth_headers, preview_setup, db_session, gemini):
    async def prepare(pieces=LAYERED, *, dressed=True):
        await configure_layers(db_session, preview_setup, pieces)
        await upload(client, auth_headers)
        if dressed:
            await upload_angle(client, auth_headers, "dressed", "green")

    async def draw(note=NOTE):
        if note is None:
            return await client.post(preview_setup["url"], headers=auth_headers)
        return await client.post(
            preview_setup["url"] + "?regenerate=true", headers=auth_headers, json={"note": note}
        )

    async def row():
        db_session.expire_all()
        return await db_session.get(OutfitPreview, preview_setup["outfit"])

    def files():
        return set(preview_setup["folder"].glob("*.jpg"))

    return SimpleNamespace(prepare=prepare, draw=draw, row=row, files=files)


def assert_refused(response):
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": "PREVIEW_REFUSED"}


@pytest.mark.parametrize("dressed", [True, False], ids=["photo-in-clothes", "angles"])
@pytest.mark.parametrize("refusing_call", [0, 1], ids=["first-call", "second-call"])
async def test_a_refusal_keeps_the_old_picture_and_makes_no_later_call(
    refusing_call, dressed, studio, gemini, db_session, preview_setup
):
    await studio.prepare(dressed=dressed)
    assert (await studio.draw(note=None)).status_code == 200
    saved = await studio.row()
    before = (dict(saved.paths), saved.created_at, studio.files())
    gemini.requests.clear()
    gemini.answers[:] = [answered(PICTURE)] * refusing_call + [REFUSAL]

    assert_refused(await studio.draw())

    assert len(gemini.requests) == refusing_call + 1
    saved = await studio.row()
    assert (dict(saved.paths), saved.created_at, studio.files()) == before
    assert saved.claim_id is None and saved.started_at is None
    assert (
        await db_session.scalars(
            select(PreviewFeedback).where(PreviewFeedback.user_id == preview_setup["user"])
        )
    ).all() == []
    # The claim is free, so other words draw.
    assert (await studio.draw("smiling")).status_code == 200


async def test_a_refused_first_drawing_leaves_no_picture(
    studio, gemini, client, auth_headers, preview_setup
):
    await studio.prepare()
    before = studio.files()
    gemini.answers[:] = [REFUSAL]

    assert_refused(await studio.draw())

    assert studio.files() == before
    read = await client.get(preview_setup["url"], headers=auth_headers)
    assert read.status_code == 404 and read.json() == {"detail": "NO_PREVIEW"}


@pytest.mark.parametrize(
    "payload,reason",
    [
        ({"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}, "PROHIBITED_CONTENT"),
        ({"candidates": [{"finishReason": "IMAGE_SAFETY"}]}, "IMAGE_SAFETY"),
        ({"candidates": [{"finishReason": "PROHIBITED_CONTENT"}]}, "PROHIBITED_CONTENT"),
        (
            {"candidates": [{"finishReason": "IMAGE_PROHIBITED_CONTENT"}]},
            "IMAGE_PROHIBITED_CONTENT",
        ),
        (answered({"text": "No."}, finishReason="SAFETY"), "SAFETY"),
    ],
)
async def test_a_reported_block_is_a_refusal(payload, reason, studio, gemini):
    await studio.prepare()
    gemini.answers[:] = [payload]

    assert_refused(await studio.draw())

    assert len(gemini.requests) == 1
    [call] = gemini.records
    assert (call["error_kind"], call["outcome"]) == ("refused", "error")
    assert call["answer"]["refusal"] == reason


async def test_the_reason_is_recorded_and_the_note_is_not(studio, gemini):
    await studio.prepare()
    gemini.answers[:] = [
        answered({"text": f"REFUSED: I will not draw {NOTE.upper()}. " + "x" * 900})
    ]

    assert_refused(await studio.draw())

    [call] = gemini.records
    assert (call["error_kind"], call["outcome"]) == ("refused", "error")
    assert call["answer"]["refusal"].startswith("I will not draw [note]. xxx")
    assert len(call["answer"]["refusal"]) == 300
    assert NOTE not in str(call).lower()


async def test_a_picture_with_text_beside_it_is_a_picture(studio, gemini):
    await studio.prepare()
    gemini.answers[:] = [
        answered({"text": f"REFUSED: {REASON}"}, PICTURE, finishReason="STOP"),
    ]

    assert (await studio.draw()).status_code == 200

    assert len(gemini.requests) == 2
    assert [call["outcome"] for call in gemini.records] == ["success", "success"]


@pytest.mark.parametrize(
    "payload,note",
    [
        (answered({"text": "Here is an idea."}), NOTE),
        ({"candidates": [{"finishReason": "OTHER"}]}, NOTE),
        # Without a note there are no words to change.
        ({"promptFeedback": {"blockReason": "SAFETY"}}, None),
        (REFUSAL, None),
    ],
)
async def test_other_answers_without_a_picture_stay_preview_failed(payload, note, studio, gemini):
    await studio.prepare()
    gemini.answers[:] = [payload]

    response = await studio.draw(note)

    assert response.status_code == 502, response.text
    assert response.json() == {"detail": "PREVIEW_FAILED"}


@pytest.mark.parametrize("dressed", [True, False], ids=["photo-in-clothes", "angles"])
async def test_only_a_note_adds_the_refusal_line_and_text(dressed, studio, gemini):
    first, last = (load_prompt(f"outfit_preview_refusal{name}") for name in ("_first", ""))
    await studio.prepare(dressed=dressed)

    assert (await studio.draw(note=None)).status_code == 200
    for body in gemini.requests:
        assert "REFUSED:" not in request_prompt(body)
        assert body["generationConfig"]["responseModalities"] == ["IMAGE"]

    gemini.requests.clear()
    assert (await studio.draw("smiling")).status_code == 200
    prompts = [request_prompt(body) for body in gemini.requests]
    assert len(prompts) == 2
    assert first in prompts[0] and last not in prompts[0]
    assert last in prompts[1] and first not in prompts[1]
    for body in gemini.requests:
        assert body["generationConfig"]["responseModalities"] == ["TEXT", "IMAGE"]


async def test_a_single_call_gets_the_last_call_line(studio, gemini):
    await studio.prepare([("t-shirt", "base"), ("pants", "base")], dressed=False)

    assert (await studio.draw("smiling")).status_code == 200

    [body] = gemini.requests
    assert load_prompt("outfit_preview_refusal") in request_prompt(body)


async def test_token_counts_stay_under_image(studio, gemini):
    await studio.prepare()
    counted = {**answered(PICTURE), "usageMetadata": {"totalTokenCount": 7}}
    gemini.answers[:] = [counted, counted]

    assert (await studio.draw("smiling")).status_code == 200

    saved = await studio.row()
    assert saved.usage["IMAGE"]["totalTokenCount"] == 14
    assert "TEXT" not in saved.usage


async def test_a_refused_note_on_a_first_drawing_is_not_kept_or_learned_from(
    studio, gemini, client, auth_headers, preview_setup, db_session, monkeypatch
):
    learned = AsyncMock()
    monkeypatch.setattr(preview_service, "queue_note", learned)
    await studio.prepare()
    gemini.answers[:] = [REFUSAL]

    assert_refused(
        await client.post(preview_setup["url"], headers=auth_headers, json={"note": NOTE})
    )

    kept = select(PreviewFeedback).where(PreviewFeedback.user_id == preview_setup["user"])
    assert (await db_session.scalars(kept)).all() == []
    learned.assert_not_awaited()
    # Other words are kept and learned from.
    other = await client.post(preview_setup["url"], headers=auth_headers, json={"note": "smiling"})
    assert other.status_code == 200, other.text
    assert [entry.note for entry in (await db_session.scalars(kept)).all()] == ["smiling"]
    learned.assert_awaited_once()


async def test_an_answer_with_no_picture_and_no_refusal_is_recorded_as_failed(studio, gemini):
    await studio.prepare()
    gemini.answers[:] = [answered({"text": "Here is an idea."}, finishReason="STOP")]

    assert (await studio.draw()).status_code == 502

    [call] = gemini.records
    assert (call["error_kind"], call["outcome"]) == ("invalid_answer", "error")
    assert "refusal" not in call["answer"]
