import base64
import json
import random
import time
from io import BytesIO
from pathlib import Path
from threading import Event
from uuid import uuid4

import httpx
import pytest
from conftest import (
    HANG_CEILING,
    NIGHTLY_BULK_ACTION_LIMIT,
    NIGHTLY_BULK_UPLOAD_LIMIT,
    NIGHTLY_UPLOAD_SIZE_MB,
)
from PIL import Image, ImageDraw
from test_journeys import account as account
from test_journeys import add_piece, day_before, make_outfit, request, wear


def photo(color):
    image = Image.new("RGB", (80, 120), color)
    drawing = ImageDraw.Draw(image)
    generator = random.Random(color)
    for row in range(6):
        for column in range(4):
            shade = generator.randrange(256)
            drawing.rectangle(
                (column * 20, row * 20, column * 20 + 19, row * 20 + 19), fill=(shade, shade, shade)
            )
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    return buffer.getvalue()


def orientation_photo(color):
    image = Image.open(BytesIO(photo(color)))
    drawing = ImageDraw.Draw(image)
    drawing.rectangle((0, 0, 19, 19), fill="black")
    drawing.rectangle((60, 100, 79, 119), fill="white")
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    return buffer.getvalue()


def wait_for_ready(client, path):
    deadline = time.monotonic() + HANG_CEILING
    while time.monotonic() < deadline:
        item = request(client, "GET", path)
        if "item" in item:
            item = item["item"]
        if item["status"] == "ready":
            return item
        assert item["status"] != "error", item
        Event().wait(0.1)
    pytest.fail(f"Item did not become ready: {path}")


def wait_for_error(client, item_id):
    deadline = time.monotonic() + HANG_CEILING
    while time.monotonic() < deadline:
        item = request(client, "GET", f"/items/{item_id}")
        if item["status"] == "error":
            return item
        assert item["status"] == "processing", item
        Event().wait(0.1)
    pytest.fail(f"Item did not report an analysis error: {item_id}")


def wait_for_progress(client, condition):
    deadline = time.monotonic() + HANG_CEILING
    while time.monotonic() < deadline:
        progress = request(client, "GET", "/items/tagging-progress")
        if condition(progress):
            return progress
        Event().wait(0.1)
    pytest.fail(f"Tagging progress did not reach the expected state: {progress}")


def photo_size(client, item, field="image_url"):
    response = client.get(item[field].replace("/photos/", "/api/v1/", 1))
    assert response.status_code == 200, response.text
    return Image.open(BytesIO(response.content)).size


def assert_green_background(photo):
    red, green, blue, alpha = photo.convert("RGBA").getpixel((0, photo.height - 1))
    assert green > 200 and max(red, blue) < 60 and alpha == 255


def displayed_photo(client, item, field="image_url"):
    response = client.get(item[field].replace("/photos/", "/api/v1/", 1))
    assert response.status_code == 200, response.text
    return Image.open(BytesIO(response.content))


def wait_for_photo_changes(client, items, previous, count):
    deadline = time.monotonic() + HANG_CEILING
    while time.monotonic() < deadline:
        current = [request(client, "GET", f"/items/{item['id']}") for item in items]
        assert all(item["status"] != "error" for item in current), current
        changed = [item for item in current if item["image_path"] != previous[item["id"]]]
        if len(changed) == count and all(item["status"] == "ready" for item in current):
            return changed
        Event().wait(0.1)
    pytest.fail(f"Photo jobs did not finish: {current}")


def set_ai_replies(address, replies):
    response = httpx.post(f"{address}/reply", json={"replies": replies}, timeout=5, trust_env=False)
    response.raise_for_status()


def set_decision_replies(address, replies):
    httpx.post(f"{address}/decision", json=replies, timeout=5, trust_env=False).raise_for_status()


def wait_for_calls(client, item_id, count):
    deadline = time.monotonic() + HANG_CEILING
    while time.monotonic() < deadline:
        calls = [
            call
            for call in request(client, "GET", "/ai-calls", params={"limit": 100})["items"]
            if call["resource_id"] == item_id
        ]
        if len(calls) >= count:
            return calls
        Event().wait(0.1)
    pytest.fail(f"Analysis calls did not appear: {calls}")


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_bulk_photo_edits_and_restore(account, local_ai):
    blocking, rotating, queued_removal = [
        request(
            account,
            "POST",
            "/items",
            expected=201,
            files={"image": (f"{color}.jpg", orientation_photo(color), "image/jpeg")},
            data={"skip_ai": "true"},
        )
        for color in ("black", "white", "tan")
    ]
    set_ai_replies(local_ai, [{"content": "", "finish_reason": "length"}] * 2)
    failed = request(
        account,
        "POST",
        "/items",
        expected=201,
        files={"image": ("failed.jpg", photo("pink"), "image/jpeg")},
    )
    wait_for_error(account, failed["id"])
    progress = request(account, "GET", "/items/tagging-progress")
    assert any(entry["item_id"] == failed["id"] for entry in progress["failures"])
    httpx.post(
        f"{local_ai}/background", json={"status": 503}, timeout=5, trust_env=False
    ).raise_for_status()
    request(account, "POST", f"/items/{failed['id']}/remove-background", json={})
    assert wait_for_error(account, failed["id"])["processing_kind"] == "background_removal"
    httpx.post(
        f"{local_ai}/background", json={"status": 503, "hold": True}, timeout=5, trust_env=False
    ).raise_for_status()
    job = request(account, "POST", f"/items/{blocking['id']}/remove-background", json={})
    deadline = time.monotonic() + HANG_CEILING
    while time.monotonic() < deadline:
        if httpx.get(f"{local_ai}/background", timeout=5, trust_env=False).json()["started"]:
            break
        Event().wait(0.1)
    else:
        pytest.fail("Background removal did not reach the stand-in")
    processing = request(account, "GET", f"/items/{blocking['id']}")
    assert job["status"] == "queued" and job["job_id"]
    assert processing["status"] == "processing"
    assert processing["processing_kind"] == "background_removal"
    assert processing["ai_started_at"] is not None
    job = request(account, "POST", f"/items/{queued_removal['id']}/remove-background", json={})
    waiting = request(account, "GET", f"/items/{queued_removal['id']}")
    assert job["status"] == "queued" and job["job_id"]
    assert waiting["status"] == "processing" and waiting["processing_kind"] == "background_removal"
    assert waiting["ai_started_at"] is None
    queued = request(
        account,
        "POST",
        "/items/bulk/rotate",
        json={"item_ids": [rotating["id"]], "direction": "cw"},
    )
    assert queued["queued"] == 1 and queued["failed"] == queued["skipped"] == 0
    assert queued["errors"] == [] and queued["next_cursor"] is None and queued["has_more"] is False
    waiting = request(account, "GET", f"/items/{rotating['id']}")
    assert waiting["status"] == "processing" and waiting["processing_kind"] == "rotate"
    assert waiting["image_path"] == rotating["image_path"]
    set_ai_replies(local_ai, [{"hold": True, "content": '{"type":"shirt"}'}])
    analyzing = request(
        account,
        "POST",
        "/items",
        expected=201,
        files={"image": ("analysis.jpg", photo("aqua"), "image/jpeg")},
    )
    progress = wait_for_progress(
        account,
        lambda value: (
            value["analyzing"] == 1
            and any(entry["item_id"] == analyzing["id"] for entry in value["current"])
        ),
    )
    assert progress["batch_total"] == 1 and progress["batch_failed"] == 0
    assert progress["current"][0]["item_id"] == analyzing["id"]
    httpx.post(
        f"{local_ai}/background", json={"status": 200}, timeout=5, trust_env=False
    ).raise_for_status()
    httpx.post(
        f"{local_ai}/release", json={"gate": "second"}, timeout=5, trust_env=False
    ).raise_for_status()
    wait_for_ready(account, f"/items/{blocking['id']}")
    wait_for_ready(account, f"/items/{queued_removal['id']}")
    wait_for_photo_changes(account, [rotating], {rotating["id"]: rotating["image_path"]}, 1)
    progress = request(account, "GET", "/items/tagging-progress")
    assert progress["batch_total"] == 1 and progress["batch_failed"] == 0
    assert progress["failures"] == []
    httpx.post(f"{local_ai}/release", timeout=5, trust_env=False).raise_for_status()
    wait_for_ready(account, f"/items/{analyzing['id']}")
    for item in (blocking, rotating, failed, queued_removal, analyzing):
        request(account, "DELETE", f"/items/{item['id']}", expected=204)
    items = []
    for color in ("red", "green", "blue", "purple", "yellow"):
        items.append(
            request(
                account,
                "POST",
                "/items",
                expected=201,
                files={"image": (f"{color}.jpg", orientation_photo(color), "image/jpeg")},
                data={"skip_ai": "true"},
            )
        )
    previous = {item["id"]: item["image_path"] for item in items}
    queued = request(
        account, "POST", "/items/bulk/rotate", json={"select_all": True, "direction": "cw"}
    )
    assert queued["queued"] == NIGHTLY_BULK_ACTION_LIMIT and queued["has_more"] is True
    rotated = wait_for_photo_changes(account, items, previous, NIGHTLY_BULK_ACTION_LIMIT)
    original_corners = {
        item["id"]: displayed_photo(account, item).convert("RGB").getpixel((0, 0))
        for item in rotated
    }
    for item in rotated:
        assert item["processing_kind"] is None and item["ai_started_at"] is None
        for field in ("image_url", "medium_url", "thumbnail_url"):
            width, height = photo_size(account, item, field)
            assert width > height
        assert max(displayed_photo(account, item).convert("RGB").getpixel((109, 10))) < 30

    previous = {
        item["id"]: request(account, "GET", f"/items/{item['id']}")["image_path"] for item in items
    }
    queued = request(account, "POST", "/items/bulk/remove-background", json={"select_all": True})
    assert queued["queued"] == NIGHTLY_BULK_ACTION_LIMIT and queued["has_more"] is True
    cutouts = wait_for_photo_changes(account, items, previous, NIGHTLY_BULK_ACTION_LIMIT)
    for item in cutouts:
        cutout = displayed_photo(account, item)
        assert cutout.format == "PNG"
        cutout = cutout.convert("RGBA")
        assert cutout.getpixel((2, 2))[3] == 0
        assert cutout.getpixel((cutout.width // 2, cutout.height // 2))[3] == 255
        for field in ("medium_url", "thumbnail_url"):
            preview = displayed_photo(account, item, field)
            assert preview.format == "WEBP"
            assert preview.convert("RGBA").getpixel((2, 2))[3] < 255

    selected_ids = {item["id"] for item in cutouts}
    fresh = next(item for item in items if item["id"] not in selected_ids)
    queued = request(
        account,
        "POST",
        "/items/bulk/remove-background",
        json={"item_ids": [fresh["id"]], "bg_color": "#00ff00"},
    )
    assert queued["queued"] == 1, queued
    solid = wait_for_ready(account, f"/items/{fresh['id']}")
    assert solid["original_image_path"] is not None
    assert_green_background(displayed_photo(account, solid))
    selected = cutouts[0]
    queued = request(
        account,
        "POST",
        f"/items/{selected['id']}/remove-background",
        json={"bg_color": "#00ff00"},
    )
    assert queued["status"] == "queued"
    [solid_cutout] = wait_for_photo_changes(
        account, [selected], {selected["id"]: selected["image_path"]}, 1
    )
    assert_green_background(displayed_photo(account, solid_cutout))
    restored = request(account, "POST", f"/items/{solid_cutout['id']}/restore-original")
    restored_pixel = displayed_photo(account, restored).convert("RGBA").getpixel((0, 0))
    assert restored_pixel[3] == 255
    assert all(
        abs(actual - expected) < 30
        for actual, expected in zip(
            restored_pixel[:3], original_corners[selected["id"]], strict=True
        )
    )

    for item in items:
        if item["id"] not in selected_ids:
            request(account, "DELETE", f"/items/{item['id']}", expected=204)
    current = [request(account, "GET", f"/items/{item_id}") for item_id in selected_ids]
    queued = request(
        account, "POST", "/items/bulk/rotate", json={"select_all": True, "direction": "ccw"}
    )
    assert queued["queued"] == NIGHTLY_BULK_ACTION_LIMIT and queued["has_more"] is False
    wait_for_photo_changes(
        account,
        current,
        {item["id"]: item["image_path"] for item in current},
        NIGHTLY_BULK_ACTION_LIMIT,
    )
    for size in (100, 1000):
        image = Image.new("RGB", (size, size), "red")
        drawing = ImageDraw.Draw(image)
        generator = random.Random(size)
        for index in range(12):
            shade = generator.randrange(256)
            drawing.rectangle(
                (index * size // 12, 0, (index + 1) * size // 12, size // 5),
                fill=(shade, 0, 0),
            )
        drawing.rectangle(
            (size * 3 // 10, size * 3 // 10, size * 7 // 10, size * 7 // 10), fill="blue"
        )
        buffer = BytesIO()
        image.save(buffer, format="JPEG")
        piece = request(
            account,
            "POST",
            "/items",
            expected=201,
            files={"image": (f"cutout-{size}.jpg", buffer.getvalue(), "image/jpeg")},
            data={"skip_ai": "true"},
        )
        request(account, "POST", f"/items/{piece['id']}/remove-background", json={})
        cutout = wait_for_ready(account, f"/items/{piece['id']}")
        assert displayed_photo(account, cutout).convert("RGBA").getpixel((5, 5))[3] == 0
        set_ai_replies(local_ai, [{"content": '{"type":"shirt"}'}, {"content": "Blue shirt"}])
        assert request(account, "POST", f"/items/{piece['id']}/analyze")["status"] == "queued"
        analyzed = wait_for_ready(account, f"/items/{piece['id']}")
        assert analyzed["type"] == "shirt"
        seen = httpx.get(f"{local_ai}/ai-inputs", timeout=5, trust_env=False)
        seen.raise_for_status()
        encoded = seen.json()["images"][0].split(",", 1)[1]
        sent = Image.open(BytesIO(base64.b64decode(encoded))).convert("RGB")
        middle = sent.width // 2
        assert min(sent.getpixel((5, 5))) > 245
        assert sent.getpixel((middle, middle))[2] > 200
        assert sent.getpixel((middle, middle))[0] < 20
    large = Image.new("RGB", (4800, 3600), "green")
    ImageDraw.Draw(large).rectangle((100, 200, 900, 1600), fill="white")
    buffer = BytesIO()
    large.save(buffer, format="JPEG", quality=80)
    uploaded = request(
        account,
        "POST",
        "/items",
        expected=201,
        files={"image": ("large.jpg", buffer.getvalue(), "image/jpeg")},
        data={"skip_ai": "true"},
    )
    assert photo_size(account, uploaded, "image_url") == (2400, 1800)
    assert photo_size(account, uploaded, "medium_url") == (800, 600)
    assert photo_size(account, uploaded, "thumbnail_url") == (400, 300)
    httpx.post(
        f"{local_ai}/background", json={"status": 503}, timeout=5, trust_env=False
    ).raise_for_status()
    request(account, "POST", f"/items/{uploaded['id']}/remove-background", json={})
    failed = wait_for_error(account, uploaded["id"])
    assert failed["processing_kind"] == "background_removal"
    httpx.post(
        f"{local_ai}/background", json={"status": 200}, timeout=5, trust_env=False
    ).raise_for_status()
    request(account, "POST", f"/items/{uploaded['id']}/remove-background", json={})
    retried = wait_for_ready(account, f"/items/{uploaded['id']}")
    assert displayed_photo(account, retried).convert("RGBA").getpixel((2, 2))[3] == 0


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_add_and_rotate_photo(account, local_ai, server):
    empty = request(account, "GET", "/items")
    assert empty["total"] == 0
    assert empty["items"] == []
    features = httpx.get(f"{server}/api/v1/health/features", timeout=5, trust_env=False)
    assert features.status_code == 200
    assert isinstance(features.json()["background_removal"], bool)
    assert features.json()["max_bulk_upload_count"] == NIGHTLY_BULK_UPLOAD_LIMIT
    assert features.json()["max_upload_size_mb"] == NIGHTLY_UPLOAD_SIZE_MB
    item = request(
        account,
        "POST",
        "/items",
        expected=201,
        files={"image": ("shirt.jpg", orientation_photo("blue"), "image/jpeg")},
        data={
            "type": "shirt",
            "name": "Blue shirt",
            "indoor_only": "true",
            "skip_ai": "true",
            "colors": "Charcoal,gray",
            "primary_color": "Charcoal",
        },
    )
    item_id = item["id"]
    detail = request(account, "GET", f"/items/{item_id}")
    assert (detail["id"], detail["name"], detail["indoor_only"]) == (item_id, "Blue shirt", True)
    assert detail["colors"] == ["gray"] and detail["primary_color"] == "gray"
    assert photo_size(account, detail) == (80, 120)
    request(
        account,
        "POST",
        f"/items/{item_id}/images",
        expected=413,
        files={
            "image": (
                "too-large.jpg",
                orientation_photo("red") + bytes(NIGHTLY_UPLOAD_SIZE_MB * 1024 * 1024),
                "image/jpeg",
            )
        },
    )
    assert request(account, "GET", f"/items/{item_id}")["image_url"] == detail["image_url"]
    rotated = request(account, "POST", f"/items/{item_id}/rotate")
    assert photo_size(account, rotated) == (120, 80)
    assert max(displayed_photo(account, rotated).convert("RGB").getpixel((109, 10))) < 30
    for field in ("image_url", "medium_url", "thumbnail_url"):
        assert rotated[field] != detail[field]
        width, height = photo_size(account, rotated, field)
        assert width > height
    assert photo_size(account, request(account, "GET", f"/items/{item_id}")) == (120, 80)
    assert request(account, "GET", "/items")["total"] == 1
    detection = request(account, "POST", f"/items/{item_id}/detect-garments")
    assert detection["garments"] == []
    set_ai_replies(local_ai, [{"status": 503}] * 2)
    unavailable = request(account, "POST", f"/items/{item_id}/detect-garments", expected=502)
    assert unavailable["detail"] == "The AI service could not be reached"
    boxes = [
        {"left": 0, "top": 0, "right": 50, "bottom": 50},
        {"left": 10, "top": 10, "right": 12, "bottom": 50},
        {"left": 10, "top": 10, "right": 50, "bottom": 12},
        {"left": 30, "top": 30, "right": 30, "bottom": 60},
    ]
    garments = [
        {"type": "culottes", "colors": ["Blue", "blue", 3, "nonsense"], "box": box} for box in boxes
    ]
    garments.extend(
        {
            "type": "shirt",
            "colors": ["blue"],
            "box": {"left": index * 10, "top": 55, "right": index * 10 + 9, "bottom": 95},
        }
        for index in range(10)
    )
    set_ai_replies(
        local_ai, [{"content": f"Result: ```json\n{json.dumps({'garments': garments})}\n```"}]
    )
    detection = request(account, "POST", f"/items/{item_id}/detect-garments")
    schema = account.get("/openapi.json")
    assert schema.status_code == 200
    split_limit = schema.json()["components"]["schemas"]["SplitRequest"]["properties"]["boxes"][
        "maxItems"
    ]
    assert len(detection["garments"]) == split_limit
    assert all(
        garment["width"] > 0.02 and garment["height"] > 0.02 for garment in detection["garments"]
    )
    garment = detection["garments"][0]
    assert garment["type"] == "unknown"
    assert garment["colors"] == ["blue"]
    assert (garment["left"], garment["top"], garment["width"], garment["height"]) == (
        0,
        0,
        0.5,
        0.5,
    )
    missing_id = uuid4()
    request(account, "POST", f"/items/{missing_id}/detect-garments", expected=404)
    request(
        account,
        "POST",
        f"/items/{missing_id}/split",
        expected=404,
        json={"boxes": [{"left": 0, "top": 0, "width": 0.5, "height": 0.5}]},
    )
    for bad_boxes in (
        [],
        [{"left": 0.8, "top": 0.1, "width": 0.5, "height": 0.2}],
        [{"left": 0, "top": 0, "width": 0.1, "height": 0.1}] * 9,
    ):
        request(account, "POST", f"/items/{item_id}/split", expected=422, json={"boxes": bad_boxes})
    single_box = {"left": 0, "top": 0, "width": 0.1, "height": 0.1}
    refused = request(
        account,
        "POST",
        f"/items/{item_id}/split",
        expected=400,
        json={"boxes": [single_box] * (NIGHTLY_BULK_UPLOAD_LIMIT + 1)},
    )
    assert refused["detail"] == f"Maximum {NIGHTLY_BULK_UPLOAD_LIMIT} images per bulk upload"
    assert request(account, "GET", "/items")["total"] == 1
    assert request(account, "GET", f"/items/{item_id}")["is_archived"] is False
    split = request(
        account,
        "POST",
        f"/items/{item_id}/split",
        expected=201,
        json={"boxes": [{"left": 0, "top": 0, "width": 0.5, "height": 0.5}]},
    )
    assert split["source_id"] == item_id
    assert len(split["item_ids"]) == 1
    assert request(account, "GET", f"/items/{item_id}")["is_archived"] is True
    request(account, "POST", f"/items/{item_id}/remove-background", expected=409, json={})
    request(account, "POST", f"/items/{missing_id}/remove-background", expected=404, json={})
    crop = wait_for_ready(account, f"/items/{split['item_ids'][0]}")
    assert photo_size(account, crop)[0] < 120
    for _attempt in range(3):
        request(
            account,
            "POST",
            f"/items/{missing_id}/split",
            expected=404,
            json={"boxes": [single_box]},
        )
    request(
        account, "POST", f"/items/{crop['id']}/split", expected=429, json={"boxes": [single_box]}
    )
    assert request(account, "GET", f"/items/{crop['id']}")["is_archived"] is False
    assert request(account, "GET", "/items")["total"] == 1

    photographed = add_piece(account, "shirt", label="alternate main photo")
    piece = f"/items/{photographed['id']}"
    drawing = Image.new("RGBA", (80, 120))
    ImageDraw.Draw(drawing).rectangle((12, 12, 67, 107), fill="blue")
    encoded = BytesIO()
    drawing.save(encoded, format="PNG")
    reply = {"inlineData": {"data": base64.b64encode(encoded.getvalue()).decode()}}
    httpx.post(
        f"{local_ai}/picture", json={"reply": {"candidates": [{"content": {"parts": [reply]}}]}}
    ).raise_for_status()
    redrawn = request(account, "POST", piece + "/redraw-photo", json={})
    assert redrawn["photo_redraw"]["selected"] == "redrawn", redrawn["photo_redraw"]
    extra = request(
        account,
        "POST",
        piece + "/images",
        expected=201,
        files={"image": ("back.jpg", photo("green"), "image/jpeg")},
    )
    before = request(account, "GET", piece)
    promote = piece + f"/images/{extra['id']}/set-primary"
    pictures = {
        "earlier real": before["photo_choices"]["original"],
        "saved AI": before["photo_choices"]["redrawn"],
        "displayed AI": before["image_url"],
        "new real": extra["image_url"],
    }
    labels = {url: label for label, url in pictures.items()}

    def list_pictures(stage, detail):
        main = labels[detail["image_url"]]
        gallery = [labels[image["image_url"]] for image in detail["additional_images"]]
        choices = {kind: labels[url] for kind, url in detail["photo_choices"].items()}
        print(f"{stage}: main={main}, extras={gallery}, choices={choices}")

    list_pictures("Before", before)
    after = request(account, "POST", promote)
    list_pictures("Promote new real", after)
    assert after["image_url"] == pictures["new real"]
    assert [image["image_url"] for image in after["additional_images"]] == [
        pictures["earlier real"]
    ]
    assert after["photo_choices"]["redrawn"] == pictures["saved AI"]
    back = request(account, "POST", promote)
    list_pictures("Promote earlier real", back)
    assert back["photo_choices"]["original"] == pictures["earlier real"]
    again = request(account, "POST", promote)
    list_pictures("Promote new real again", again)
    assert again["image_url"] == pictures["new real"]
    shown = request(account, "POST", piece + "/photo/redrawn")
    assert displayed_photo(account, shown).tobytes() == displayed_photo(account, before).tobytes()
    restored = request(account, "POST", piece + "/photo/original")
    assert displayed_photo(account, restored).tobytes() == displayed_photo(account, extra).tobytes()
    labels[restored["image_url"]] = "new real"
    list_pictures("Show my photo", restored)
    assert [image["image_url"] for image in restored["additional_images"]] == [
        pictures["earlier real"]
    ]


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_import_photos_and_complete_analysis(account, local_ai):
    progress = request(account, "GET", "/items/tagging-progress")
    assert progress["batch_total"] == progress["batch_completed"] == 0
    assert progress["current"] == progress["recent"] == progress["failures"] == []
    assert progress["avg_duration_seconds"] is None
    assert progress["eta_seconds"] is None
    set_ai_replies(local_ai, [{"hold": True, "content": "{}"}])
    first = request(
        account,
        "POST",
        "/items",
        expected=201,
        data={"name": "First import"},
        files={"image": ("cyan.jpg", photo("cyan"), "image/jpeg")},
    )
    progress = wait_for_progress(account, lambda value: value["analyzing"] == 1)
    assert progress["batch_total"] == 1
    assert progress["current"][0]["name"] == "First import"
    assert progress["current"][0]["started_at"] is not None
    assert progress["current"][0]["image_url"] is not None
    second = request(
        account,
        "POST",
        "/items",
        expected=201,
        data={"name": "Second import"},
        files={"image": ("pink.jpg", photo("pink"), "image/jpeg")},
    )
    progress = wait_for_progress(account, lambda value: value["processing"] == 2)
    assert (progress["queued"], progress["analyzing"], progress["batch_total"]) == (1, 1, 2)
    assert [entry["item_id"] for entry in progress["current"]] == [first["id"]]
    released = httpx.post(f"{local_ai}/release", timeout=5, trust_env=False)
    released.raise_for_status()
    wait_for_ready(account, f"/items/{first['id']}")
    wait_for_ready(account, f"/items/{second['id']}")
    progress = request(account, "GET", "/items/tagging-progress")
    assert progress["completed"] == 2
    assert progress["batch_total"] == 0
    assert {entry["item_id"] for entry in progress["recent"]} >= {first["id"], second["id"]}
    assert all(entry["completed_at"] is not None for entry in progress["recent"])
    assert all(entry["duration_seconds"] >= 0 for entry in progress["recent"])
    cutoff = {"content": "", "finish_reason": "length"}
    set_ai_replies(
        local_ai,
        [{**cutoff, "hold": True}, cutoff, cutoff, cutoff, {"hold": "second", "content": "{}"}],
    )
    batch = request(
        account,
        "POST",
        "/items/bulk",
        expected=201,
        files=[
            ("images", (f"{color}.jpg", photo(color), "image/jpeg"))
            for color in ("silver", "lime", "teal")
        ],
    )
    assert batch["successful"] == 3
    failed_items = [entry["item"] for entry in batch["results"][:2]]
    last_item = batch["results"][2]["item"]
    httpx.post(f"{local_ai}/release", timeout=5, trust_env=False).raise_for_status()
    progress = wait_for_progress(
        account, lambda value: value["failed"] == 2 and value["analyzing"] == 1
    )
    assert (progress["batch_failed"], progress["batch_total"]) == (2, 3)
    failures = {entry["item_id"]: entry["error"] for entry in progress["failures"]}
    for failed in failed_items:
        failed_item = wait_for_error(account, failed["id"])
        assert "cut off" in failed_item["ai_error"]
        assert failures[failed["id"]] == failed_item["ai_error"]
    httpx.post(
        f"{local_ai}/release", json={"gate": "second"}, timeout=5, trust_env=False
    ).raise_for_status()
    wait_for_ready(account, f"/items/{last_item['id']}")
    for failed in failed_items:
        set_ai_replies(local_ai, [{"content": '{"type":"shirt"}'}, {"content": "A shirt"}])
        assert request(account, "POST", f"/items/{failed['id']}/analyze")["status"] == "queued"
        assert wait_for_ready(account, f"/items/{failed['id']}")["type"] == "shirt"
    for color, failures in (
        ("maroon", [{"status": 503}] * 4),
        ("olive", [{"content": "", "finish_reason": "length"}, {"status": 503}, {"status": 503}]),
    ):
        set_ai_replies(
            local_ai,
            [*failures, {"content": '{"type":"shirt"}'}, {"content": "A shirt"}],
        )
        retrying = request(
            account,
            "POST",
            "/items",
            expected=201,
            files={"image": ("retry.jpg", photo(color), "image/jpeg")},
        )
        wait_for_progress(
            account,
            lambda progress: (
                progress["queued"] == 1
                and len(
                    httpx.get(f"{local_ai}/ai-inputs", timeout=5, trust_env=False).json()["prompts"]
                )
                >= 2
            ),
        )
        assert wait_for_ready(account, f"/items/{retrying['id']}")["type"] == "shirt"
        request(account, "DELETE", f"/items/{retrying['id']}", expected=204)
    assert request(account, "PATCH", "/users/me", json={"locale": "de"})["locale"] == "de"
    tags = {
        "type": "pants",
        "primary_color": "Charcoal",
        "colors": ["charcoal", "gray", "khaki", "teal", "army green", "light-blue"],
        "material": "denim",
        "pattern": "striped",
        "formality": "casual",
    }
    set_ai_replies(
        local_ai, [{"content": f"```json\n{json.dumps(tags)}\n```"}, {"content": "Gray pants"}]
    )
    single = request(
        account,
        "POST",
        "/items",
        expected=201,
        files={"image": ("blue.jpg", photo("blue"), "image/jpeg")},
    )
    assert single["status"] == "processing"
    assert single["tagging_status"] == "pending"
    assert single["tagged_by"] is None and single["tagged_at"] is None
    analyzed = wait_for_ready(account, f"/items/{single['id']}")
    assert analyzed["type"] == "pants"
    assert analyzed["primary_color"] == "gray"
    assert analyzed["colors"] == ["gray", "tan", "blue", "olive", "light-blue"]
    assert analyzed["material"] == "denim"
    assert analyzed["ai_description"] == "Gray pants"
    assert analyzed["tagging_status"] == "tagged"
    assert analyzed["tagged_by"] == "auto" and analyzed["tagged_at"] is not None
    calls = wait_for_calls(account, single["id"], 2)
    assert len(calls) == 2
    assert {call["feature"] for call in calls} == {"item_tagging", "item_description"}
    prompts = httpx.get(f"{local_ai}/ai-inputs", timeout=5, trust_env=False)
    prompts.raise_for_status()
    assert "German" not in prompts.json()["prompts"][0]
    assert "German" in prompts.json()["prompts"][1]
    extra_items = []
    for color, tags, description in (
        (
            "yellow",
            {"type": "pants", "primary_color": "black", "colors": ["black"], "material": "denim"},
            "Black pants",
        ),
        (
            "orange",
            {
                "type": "shirt",
                "subtype": "oxford",
                "primary_color": "blue",
                "colors": ["blue", "white"],
                "pattern": "striped",
                "material": "cotton",
                "formality": "casual",
                "confidence": 0.85,
            },
            "Blue shirt",
        ),
        ("purple", {"type": "shirt", "confidence": 1.5}, "A shirt"),
    ):
        set_ai_replies(
            local_ai,
            [{"content": f"```json\n{json.dumps(tags)}\n```"}, {"content": description}],
        )
        uploaded = request(
            account,
            "POST",
            "/items",
            expected=201,
            files={"image": (f"{color}.jpg", photo(color), "image/jpeg")},
        )
        extra_items.append(wait_for_ready(account, f"/items/{uploaded['id']}"))
    black_pants, shirt, partial = extra_items
    assert (black_pants["type"], black_pants["primary_color"], black_pants["material"]) == (
        "pants",
        "black",
        "denim",
    )
    assert (shirt["type"], shirt["subtype"], shirt["primary_color"], shirt["colors"]) == (
        "shirt",
        "oxford",
        "blue",
        ["blue", "white"],
    )
    assert (shirt["pattern"], shirt["material"], shirt["formality"]) == (
        "striped",
        "cotton",
        "casual",
    )
    assert float(shirt["ai_confidence"]) == pytest.approx(0.9)
    assert partial["type"] == "shirt" and float(partial["ai_confidence"]) == pytest.approx(0.25)
    assert "user_edited_keys" not in shirt["tags"]
    files = [
        ("images", ("red.jpg", photo("red"), "image/jpeg")),
        ("images", ("green.jpg", photo("green"), "image/jpeg")),
    ]
    result = request(account, "POST", "/items/bulk", expected=201, files=files)
    assert (result["total"], result["successful"], result["failed"]) == (2, 2, 0), result
    items = [entry["item"] for entry in result["results"]]
    assert all(entry["success"] for entry in result["results"])
    assert all(
        not entry["duplicate"] and entry["existing_item_id"] is None for entry in result["results"]
    )
    for item in items:
        assert item["status"] == "processing"
        assert item["tagging_status"] == "pending"
        ready = wait_for_ready(account, f"/items/{item['id']}")
        assert ready["tagged_by"] == "auto"
    listed = request(account, "GET", "/items")
    assert listed["total"] == 11
    assert {item["id"] for item in listed["items"]} == {
        first["id"],
        second["id"],
        *(item["id"] for item in failed_items),
        last_item["id"],
        single["id"],
        *(item["id"] for item in items),
        *(item["id"] for item in extra_items),
    }
    duplicate = request(account, "POST", "/items/bulk", expected=201, files=[files[0]])
    assert duplicate["results"][0]["success"] is False
    assert duplicate["results"][0]["error_code"] == "duplicate"
    request(
        account, "POST", "/items/bulk", expected=400, files=files, data={"upload_keys": "only-one"}
    )
    initial_preferences = request(account, "GET", "/users/me/preferences")
    assert initial_preferences["wash_intervals"].get("socks") != 2
    preferences = request(
        account, "PATCH", "/users/me/preferences", json={"wash_intervals": {"socks": 2}}
    )
    assert preferences["wash_intervals"] == {"socks": 2}
    socks = request(
        account,
        "POST",
        "/items",
        expected=201,
        data={"type": "socks"},
        files={"image": ("socks.jpg", photo("beige"), "image/jpeg")},
    )
    assert socks["type"] == "socks" and socks["effective_wash_interval"] == 2
    wait_for_ready(account, f"/items/{socks['id']}")
    request(account, "DELETE", f"/items/{socks['id']}", expected=204)
    for color, replies, field, expected in (
        (
            "navy",
            [{"content": '{"type":"kimono"}'}, {"status": 500}, {"status": 500}],
            "ai_unrecognized_type",
            "kimono",
        ),
        (
            "white",
            [{"content": '{"subtype":"maxi"}'}, {"status": 500}, {"status": 500}],
            "subtype",
            "maxi",
        ),
        (
            "black",
            [{"content": "", "finish_reason": "length"}, {"content": "A navy jumpsuit"}],
            "ai_description",
            "A navy jumpsuit",
        ),
    ):
        set_ai_replies(local_ai, replies)
        uploaded = request(
            account,
            "POST",
            "/items",
            expected=201,
            files={"image": (f"partial-{color}.jpg", photo(color), "image/jpeg")},
        )
        partial = wait_for_ready(account, f"/items/{uploaded['id']}")
        assert partial["type"] == "unknown" and partial[field] == expected
        request(account, "DELETE", f"/items/{uploaded['id']}", expected=204)
    request(
        account,
        "PATCH",
        "/users/me/preferences",
        json={"ai_endpoints": [{"name": "local", "url": f"{local_ai}/v1"}]},
    )
    set_ai_replies(
        local_ai,
        [{"error": "unavailable"}] * 4 + [{"content": "A blue shirt"}],
    )
    uploaded = request(
        account,
        "POST",
        "/items",
        expected=201,
        files={"image": ("description.jpg", photo("indigo"), "image/jpeg")},
    )
    partial = wait_for_ready(account, f"/items/{uploaded['id']}")
    assert partial["ai_description"] == "A blue shirt"
    calls = wait_for_calls(account, uploaded["id"], 5)
    assert len(calls) == 5
    description = next(call for call in calls if call["feature"] == "item_description")
    assert description["previous_call_id"] is description["fallback_reason"] is None
    request(account, "PATCH", "/users/me/preferences", json={"ai_endpoints": []})
    request(account, "DELETE", f"/items/{uploaded['id']}", expected=204)
    for mode, extension, media_type in (
        ("RGB", "jpg", "image/jpeg"),
        ("RGBA", "png", "image/png"),
    ):
        image = Image.new(mode, (100, 50), "blue")
        image.paste("red", (0, 0, 50, 50))
        exif = Image.Exif()
        exif[0x0112] = 6
        buffer = BytesIO()
        image.save(buffer, format="JPEG" if extension == "jpg" else "PNG", exif=exif)
        set_ai_replies(local_ai, [{"content": '{"type":"shirt"}'}, {"content": "A shirt"}])
        uploaded = request(
            account,
            "POST",
            "/items",
            expected=201,
            files={"image": (f"turned.{extension}", buffer.getvalue(), media_type)},
        )
        wait_for_ready(account, f"/items/{uploaded['id']}")
        seen = httpx.get(f"{local_ai}/ai-inputs", timeout=5, trust_env=False)
        seen.raise_for_status()
        encoded = seen.json()["images"][0].split(",", 1)[1]
        sent = Image.open(BytesIO(base64.b64decode(encoded))).convert("RGB")
        assert sent.size == (50, 100)
        assert sent.getpixel((25, 20))[0] > 200 and sent.getpixel((25, 80))[2] > 200
        request(account, "DELETE", f"/items/{uploaded['id']}", expected=204)

    pending_example = request(
        account,
        "POST",
        "/outfits/suggestions",
        expected=201,
        json={"items": [black_pants["id"]], "occasion": "casual"},
    )
    request(account, "PATCH", "/users/me", json={"location_lat": 40, "location_lon": -74})
    analysis = {
        "slots": [
            {
                "type": "shirt",
                "color": "blue",
                "fit": "regular",
                "pattern": "striped",
                "item_id": shirt["id"],
                "match_strength": 0.9,
            }
        ],
        "allowed_item_ids": [shirt["id"]],
    }
    set_ai_replies(local_ai, [{"content": json.dumps(analysis)}])
    look = request(
        account,
        "POST",
        "/inspiration",
        expected=201,
        files={"image": ("look.jpg", photo("pink"), "image/jpeg")},
    )
    assert look["slots"][0]["item_id"] == shirt["id"]
    assert look["items"][0]["id"] == shirt["id"]
    assert account.get(look["image_url"].replace("/photos/", "/api/v1/", 1)).status_code == 200
    assert any(entry["id"] == look["id"] for entry in request(account, "GET", "/inspiration"))
    outfit = request(account, "GET", f"/outfits/{look['outfit_id']}")
    assert outfit["saved_at"] is not None
    assert [item["id"] for item in outfit["items"]] == [shirt["id"]]
    today = account.nightly_today.isoformat()
    suggestions = request(
        account, "GET", "/suggestions", params={"date_from": today, "date_to": today}
    )
    suggestion = next(entry for entry in suggestions if entry["outfit_id"] == look["outfit_id"])
    assert suggestion["origin"] == "inspiration"
    assert suggestion["proposed_items"] == [
        {"item_id": shirt["id"], "position": 0, "layer_type": None}
    ]
    pending = request(account, "GET", "/outfits", params={"status": "pending"})
    assert look["outfit_id"] not in {entry["id"] for entry in pending["outfits"]}
    assert pending_example["id"] in {entry["id"] for entry in pending["outfits"]}


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_wishlist_to_wardrobe(account, local_ai):
    for body in ({}, {"url": ""}, {"url": "broken"}, {"url": "file:///tmp/a"}):
        request(account, "POST", "/considering/extract", expected=422, json=body)
    shop = f"http://shop.nightly.test:{httpx.URL(local_ai).port}"
    httpx.post(
        f"{local_ai}/product", json={"status": 503}, timeout=5, trust_env=False
    ).raise_for_status()
    request(account, "POST", "/considering/extract", expected=422, json={"url": f"{shop}/product"})
    httpx.post(
        f"{local_ai}/product", json={"status": 200}, timeout=5, trust_env=False
    ).raise_for_status()
    capture = request(account, "POST", "/considering/extract", json={"url": f"{shop}/product"})
    assert capture["name"] == "Linen shirt"
    assert capture["images"] == [f"{shop}/shirt.jpg"]
    assert capture["selected_size"] == "L" and capture["price"] == "20"
    assert request(account, "GET", "/considering") == []
    set_ai_replies(local_ai, [{"content": '{"type":"shirt"}'}, {"content": "A linen shirt"}])
    product = request(
        account,
        "POST",
        "/considering",
        expected=201,
        json={
            "image_urls": capture["images"],
            "source_url": capture["source_url"],
            "name": capture["name"],
            "price": capture["price"],
            "currency": capture["currency"],
            "planned_size": capture["selected_size"],
        },
    )
    product_id = product["item"]["id"]
    imported = wait_for_ready(account, f"/considering/{product_id}")
    assert imported["name"] == "Linen shirt" and imported["type"] == "shirt"
    assert photo_size(account, imported) == (80, 120)
    request(account, "DELETE", f"/items/{product_id}", expected=204)
    set_ai_replies(local_ai, [{"hold": True, "content": "{}"}])
    saved = request(
        account,
        "POST",
        "/considering/upload",
        expected=201,
        files={"image": ("coat.jpg", photo("purple"), "image/jpeg")},
        data={"metadata": json.dumps({"name": "Coat", "price": "49.95", "currency": "USD"})},
    )
    item_id = saved["item"]["id"]
    deadline = time.monotonic() + HANG_CEILING
    while time.monotonic() < deadline:
        pending = request(account, "GET", f"/considering/{item_id}")["item"]
        if pending["ai_started_at"] is not None:
            break
        assert pending["status"] == "processing"
        Event().wait(0.1)
    else:
        pytest.fail("Wishlist analysis did not start")
    assert request(account, "GET", "/items")["total"] == 0
    assert request(account, "GET", "/considering")[0]["price"] == "49.95"
    owned = request(
        account,
        "POST",
        "/items",
        expected=201,
        files={"image": ("owned.jpg", photo("gold"), "image/jpeg")},
    )
    progress = wait_for_progress(account, lambda value: value["queued"] == 1)
    assert progress["total"] == 1
    assert progress["analyzing"] == progress["failed"] == progress["completed"] == 0
    assert progress["current"] == progress["recent"] == progress["failures"] == []
    httpx.post(f"{local_ai}/release", timeout=5, trust_env=False).raise_for_status()
    wait_for_ready(account, f"/considering/{item_id}")
    wait_for_ready(account, f"/items/{owned['id']}")
    request(
        account,
        "PATCH",
        f"/items/{item_id}",
        json={
            "type": "shirt",
            "brand": "Example",
            "primary_color": "blue",
            "notes": "Line: New | Size: M | Doesnt:",
            "tags": {"fit": "regular", "material_detail": "100% cotton"},
        },
    )
    comparison = add_piece(account, "shirt", label="comparison")
    buy_pants = add_piece(account, "pants", label="buy check")
    buy_shoes = add_piece(account, "shoes", label="buy check")
    for reference, color in ((owned, "green"), (comparison, "red")):
        request(
            account,
            "PATCH",
            f"/items/{reference['id']}",
            json={
                "type": "shirt",
                "brand": "Example",
                "primary_color": color,
                "notes": "Line: Old | Rating: love | Fit: regular | Works: collar stays flat | Fabric: 100% cotton",
                "tags": {"fit": "regular", "material_detail": "100% cotton"},
            },
        )
    fixture_path = Path(__file__).resolve().parents[1] / "tests/fixtures/buy_check_score.json"
    decision = json.loads(fixture_path.read_text(encoding="utf-8"))
    decision["usage"]["cost"] = 0
    set_decision_replies(local_ai, [{"body": decision}])
    assessment = request(account, "POST", f"/considering/{item_id}/buy-check")
    assert assessment["status"] == "scored" and assessment["percentage"] == 98
    assert assessment["outfits"]["count"] == 3
    assert not any(reason["kind"] == "few_outfits" for reason in assessment["minuses"])
    for reference in (buy_pants, buy_shoes):
        request(account, "DELETE", f"/items/{reference['id']}", expected=204)
    set_decision_replies(local_ai, [{"body": decision}])
    assessment = request(account, "POST", f"/considering/{item_id}/buy-check")
    assert assessment["status"] == "scored" and assessment["outfits"]["count"] == 0
    assert assessment["pluses"] and assessment["minuses"]
    few = next(reason for reason in assessment["minuses"] if reason["kind"] == "few_outfits")
    assert few["citations"][0]["field"] == "closet.outfits_completed.count"
    assert few["citations"][0]["value"] == assessment["outfits"]["count"]
    for reason in assessment["pluses"] + assessment["minuses"] + assessment["unknowns"]:
        assert reason["citations"]
        assert all(
            "quote" in citation and "source_id" in citation for citation in reason["citations"]
        )
    for reference in (owned, comparison):
        request(
            account,
            "PATCH",
            f"/items/{reference['id']}",
            json={"notes": "Rating: love | Fabric: 100% cotton"},
        )
    decision["answers"]["feel_and_quality"]["noul"] = 0.9
    set_decision_replies(local_ai, [{"body": decision}])
    assessment = request(account, "POST", f"/considering/{item_id}/buy-check")
    assert assessment["status"] == "scored"
    assert not any(reason["kind"] == "feel_and_quality" for reason in assessment["pluses"])
    assert any(reason["kind"] == "feel_and_quality" for reason in assessment["unknowns"])
    decision["answers"]["fit_and_cut"]["noul"] = 0.2
    for excerpt in ("   ", "pinches"):
        for reference in (owned, comparison):
            request(
                account,
                "PATCH",
                f"/items/{reference['id']}",
                json={"notes": f"Rating: love | Doesnt: {excerpt}"},
            )
        set_decision_replies(local_ai, [{"body": decision}])
        assessment = request(account, "POST", f"/considering/{item_id}/buy-check")
        assert assessment["status"] == "scored"
        assert any(reason["kind"] == "fit_and_cut" for reason in assessment["minuses"]) == bool(
            excerpt.strip()
        )
        assert any(reason["kind"] == "fit_and_cut" for reason in assessment["unknowns"]) == (
            not excerpt.strip()
        )
        for reason in assessment["pluses"] + assessment["minuses"]:
            for citation in reason["citations"]:
                if citation["field"].startswith("notes."):
                    assert isinstance(citation["quote"], str) and citation["quote"].strip()
    request(account, "DELETE", f"/items/{comparison['id']}", expected=204)
    set_ai_replies(local_ai, [{"content": "", "finish_reason": "length"}] * 2)
    second = request(
        account,
        "POST",
        "/considering/upload",
        expected=201,
        files={"image": ("underwear.jpg", photo("brown"), "image/jpeg")},
        data={"metadata": json.dumps({"name": "Underwear"})},
    )
    underwear_id = second["item"]["id"]
    wait_for_error(account, underwear_id)
    progress = request(account, "GET", "/items/tagging-progress")
    assert progress["total"] == 1 and progress["failed"] == 0
    assert progress["completed"] == 1 and progress["queued"] == progress["analyzing"] == 0
    assert progress["failures"] == []
    set_ai_replies(local_ai, [{"content": '{"type":"underwear"}'}, {"content": "Underwear"}])
    assert request(account, "POST", f"/items/{underwear_id}/analyze")["status"] == "queued"
    wait_for_ready(account, f"/considering/{underwear_id}")
    request(account, "PATCH", f"/items/{underwear_id}", json={"type": "underwear"})
    pants = add_piece(account, "pants")
    shoes = add_piece(account, "shoes")
    dirty = add_piece(account, "shirt")
    outfit = make_outfit(account, [dirty])
    worn = wear(account, outfit, day_before(account, 1))
    assert request(account, "GET", f"/items/{dirty['id']}")["needs_wash"] is True
    boots = add_piece(account, "shoes", label="boots")
    viewed = make_outfit(account, [dirty, pants, shoes])
    similar_owned = make_outfit(account, [dirty, pants, boots])
    request(account, "PATCH", f"/items/{underwear_id}", json={"type": "shoes"})
    similar_unowned = request(
        account,
        "POST",
        f"/considering/{underwear_id}/outfits",
        expected=201,
        json={"companion_ids": [dirty["id"], pants["id"]]},
    )
    similar = request(account, "GET", f"/outfit-records/{viewed['id']}")["similar"]
    assert [entry["id"] for entry in similar] == [similar_owned["id"]]
    assert similar_unowned["id"] not in {entry["id"] for entry in similar}
    request(account, "PATCH", f"/items/{underwear_id}", json={"type": "underwear"})
    request(account, "DELETE", f"/items/{boots['id']}", expected=204)
    request(account, "PATCH", "/users/me", json={"location_lat": 40, "location_lon": -74})
    existing = make_outfit(account, [pants, shoes])
    request(account, "PATCH", f"/items/{underwear_id}", json={"type": "socks"})
    today = account.nightly_today.isoformat()
    dates = {"date_from": today, "date_to": today}
    before = request(account, "GET", "/suggestions", params=dates)
    set_ai_replies(local_ai, [{"select_types": ["pants", "shoes"]}])
    suggested = request(
        account, "POST", f"/considering/{underwear_id}/suggestions", expected=201, json={}
    )
    assert len(suggested) == 1 and suggested[0]["id"] != existing["id"]
    assert {item["id"] for item in suggested[0]["items"]} == {
        underwear_id,
        pants["id"],
        shoes["id"],
    }
    assert suggested[0]["unowned_item_ids"] == [underwear_id]
    assert request(account, "GET", f"/outfits/{suggested[0]['id']}")["unowned_item_ids"] == [
        underwear_id
    ]
    assert request(account, "GET", "/suggestions", params=dates) == before
    request(account, "PATCH", f"/items/{underwear_id}", json={"type": "underwear"})
    for selected, companions in (
        (item_id, []),
        (underwear_id, []),
        (item_id, [pants["id"], shoes["id"], dirty["id"]]),
    ):
        preview = request(
            account,
            "POST",
            f"/considering/{selected}/outfits",
            expected=201,
            json={"companion_ids": companions},
        )
        assert {item["id"] for item in preview["items"]} == {selected, *companions}
        assert preview["unowned_item_ids"] == [selected]
    preview_id = preview["id"]
    edited = request(account, "PATCH", f"/considering/{item_id}", json={"notes": " Fits jeans. "})
    assert edited["item"]["notes"] == "Fits jeans."
    assert edited["item"]["name"] == "Coat"
    cleared = request(account, "PATCH", f"/considering/{item_id}", json={"notes": ""})
    assert cleared["item"]["notes"] is None
    passed = request(
        account, "POST", f"/considering/{item_id}/passed", json={"reason": "Too narrow"}
    )
    assert passed["passed_reason"] == "Too narrow"
    progress = request(account, "GET", "/items/tagging-progress")
    assert progress["total"] == 4 and progress["failed"] == 0
    assert progress["completed"] == 4 and progress["queued"] == progress["analyzing"] == 0
    assert progress["current"] == progress["failures"] == []
    assert all(entry["item_id"] != item_id for entry in progress["recent"])
    assert request(account, "GET", f"/outfits/{preview_id}")["unowned_item_ids"] == [item_id]
    assert (
        request(account, "GET", "/considering", params={"state": "passed"})[0]["state"] == "passed"
    )
    restored = request(account, "POST", f"/considering/{item_id}/restore")
    assert restored["state"] == "considering"
    assert request(account, "GET", f"/outfits/{preview_id}")["unowned_item_ids"] == [item_id]
    bought = request(account, "POST", f"/considering/{item_id}/bought")
    assert bought["item"]["id"] == item_id
    assert request(account, "GET", f"/outfits/{preview_id}")["unowned_item_ids"] == []
    listing = request(account, "GET", "/outfits")
    assert (
        next(outfit for outfit in listing["outfits"] if outfit["id"] == preview_id)[
            "unowned_item_ids"
        ]
        == []
    )
    photo_path = f"/outfits/{preview_id}/photo"
    attached = request(
        account,
        "PUT",
        photo_path,
        files={"image": ("outfit.jpg", photo("silver"), "image/jpeg")},
    )
    image_url = attached["selfie_photo"]["image_url"].replace("/photos/", "/api/v1/", 1)
    assert account.get(image_url).status_code == 200
    request(account, "PUT", photo_path, expected=422)
    request(
        account, "PUT", photo_path, expected=400, files={"image": ("bad.jpg", b"bad", "image/jpeg")}
    )
    request(
        account,
        "PUT",
        photo_path,
        expected=413,
        files={"image": ("large.jpg", bytes(20 * 1024 * 1024 + 1), "image/jpeg")},
    )
    assert account.get(image_url).status_code == 200
    request(account, "POST", f"/wears/{worn['wear_id']}/undo", json={})
    request(account, "DELETE", f"/items/{underwear_id}", expected=204)
    assert request(account, "GET", "/considering") == []
    assert request(account, "GET", f"/items/{item_id}")["name"] == "Coat"
    assert request(account, "GET", "/items")["total"] == 5
